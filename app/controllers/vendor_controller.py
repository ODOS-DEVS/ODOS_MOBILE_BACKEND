import logging
import re
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from app.controllers.notification_controller import create_notification_event, order_notification_image
from app.controllers.order_cancellation_controller import settle_cancelled_package
from app.controllers.vendor_fleet_controller import apply_delivery_mode, delivery_mode_fields
from app.controllers.wallet_controller import publish_vendor_wallet_updates
from app.core.admin_pagination import normalize_page_params, paginate_scalars
from app.core.admin_permissions import list_admins_with_feature
from app.core.auth import require_admin
from app.core.config import settings
from app.core.person_name import clean_person_name
from app.core.phone import extract_phone_digits, normalize_ghana_phone
from app.core.place_name import clean_place_name
from app.core.product_taxonomy import resolve_product_taxonomy
from app.models import (
    Market,
    MerchandisingCampaign,
    NotificationEvent,
    Order,
    OrderItem,
    OrderPackage,
    Product,
    ReturnRequest,
    Review,
    ServiceCategory,
    Store,
    User,
    UserRole,
    VendorApplication,
    VendorStatus,
    VendorWallet,
    VendorWalletTransaction,
    Voucher,
)
from app.schemas.order import OrderRead, OrderStatusEventRead
from app.schemas.pagination import AdminPageRead
from app.schemas.vendor import (
    VendorAnalyticsDailyPoint,
    VendorAnalyticsRead,
    VendorApplicationListItem,
    VendorApplicationRead,
    VendorCustomerRead,
    VendorDashboardRead,
    VendorDeliverySettingsRead,
    VendorDeliverySettingsUpdate,
    VendorInventoryFeedRead,
    VendorInventoryMovementRead,
    VendorOrderItemRead,
    VendorOrderRead,
    VendorOrderStatusUpdate,
    VendorProductCreate,
    VendorProductPerformanceRead,
    VendorProductRead,
    VendorProductUpdate,
    VendorProfileRead,
    VendorStoreRead,
    VendorTopProductRead,
)
from app.services.delivery_dispatch_service import (
    offer_ready_order,
    request_courier_for_order,
)
from app.services.delivery_lifecycle_service import dispatch_package
from app.services.delivery_realtime import tell_account_changed
from app.services.delivery_service import (
    get_delivery_config,
    tracking_eta_for_vendor_status,
)
from app.services.delivery_settlement_service import returned_delivery
from app.services.distance_pricing import distance_terms
from app.services.email_service import (
    send_admin_vendor_application_email,
    send_vendor_application_approved_email,
    send_vendor_application_pending_email,
    send_vendor_application_rejected_email,
)
from app.services.finance_math import vendor_allocation_map
from app.services.inventory_service import LOW_STOCK_THRESHOLD
from app.services.media_service import (
    fetch_private_document,
    remove_media_file,
    save_image_upload,
    save_image_uploads,
    save_private_document_upload,
)
from app.services.notification_audience import ORDER_STATUS_UPDATE_KIND
from app.services.order_fulfilment_service import (
    CLOSED_ORDER_STATUSES,
    fulfilment_block_reason,
    order_awaits_cancellation_answer,
    order_is_fulfilment_eligible,
    order_was_paid_then_cancelled,
)
from app.services.order_package_service import (
    ensure_packages,
    order_tracking_eta,
    package_for_vendor,
    recompute_order_rollup,
)
from app.services.order_state_service import HOLDS_MONEY, can_advance_fulfilment
from app.services.order_timeline_service import record_order_status_event
from app.services.package_handover_service import give_shopper_a_code, hand_over_with_code, is_waiting
from app.services.package_pricing_service import (
    MAX_FREE_DELIVERY_THRESHOLD,
    MAX_VENDOR_DELIVERY_FEE,
    store_delivery_badge,
    vendor_delivery_pricing,
)
from app.services.push_service import (
    customer_order_status_push_copy,
    dispatch_customer_order_push,
)
from app.services.realtime_service import realtime_manager
from app.services.sms_service import notify_admins_by_sms
from app.services.store_verification_service import submit_certificate
from app.services.trip_service import offer_when_all_nearly_ready, travels_together
from app.services.vendor_category_service import (
    activate_business_category,
    canonical_category_title,
)

logger = logging.getLogger(__name__)

# A Ghana Card number is printed on the card as GHA-123456789-0: the fixed "GHA" prefix,
# nine digits, then a check digit. Stored in that exact printed form so two applications
# carrying the same card can never differ by spacing or a missing hyphen.
GHANA_CARD_DIGIT_COUNT = 10


def normalise_ghana_card_number(value: str | None) -> str | None:
    """Return the number as printed, or raise 422 if it is not one.

    Absent stays absent: older clients never collected this field, and an application
    that simply omits it must keep applying successfully.
    """
    if value is None or not value.strip():
        return None

    digits = "".join(character for character in value if character.isdigit())
    if len(digits) != GHANA_CARD_DIGIT_COUNT:
        # Deliberately no echo of the submitted value — it is identity data and this
        # message reaches logs and error reporters.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter your Ghana Card number as printed on the card, like GHA-123456789-0.",
        )
    return f"GHA-{digits[:9]}-{digits[9]}"


VENDOR_ACTIVE_ORDER_STATUSES = {"pending", "confirmed", "processing", "ready", "out_for_delivery"}
VENDOR_OPEN_RETURN_STATUSES = {"requested", "under_review", "approved", "awaiting_return", "received"}
# Canonical countable sales statuses for dashboard + analytics (keep in sync).
VENDOR_SALES_ORDER_STATUSES = {
    "confirmed",
    "processing",
    "ready",
    "out_for_delivery",
    "delivered",
}
VENDOR_ANALYTICS_ORDER_STATUSES = VENDOR_SALES_ORDER_STATUSES
VENDOR_CANCELLED_ORDER_STATUSES = {"cancelled", "canceled", "refunded"}
VENDOR_ALLOWED_STATUSES = {
    "pending",
    "confirmed",
    "processing",
    "ready",
    "out_for_delivery",
    "cancelled",
}
# Mirrors the mobile client's VENDOR_ORDER_NEXT_STATUS (utils/vendorOrderFulfillment.ts) —
# the app only ever offers a single "mark next stage" button, so the API should refuse
# anything the UI itself would never send (skips, reversals, or PATCHing a stale state).
# "delivered" is deliberately not reachable here: the vendor can already see any code
# stored on the order, so a vendor-entered code never actually proved a handoff. Only
# the customer (or the auto-release job, once the grace window passes) can mark an
# order delivered — see confirm_order_delivery / delivery_auto_release_service.
VENDOR_STATUS_FORWARD_TRANSITIONS = {
    "pending": "confirmed",
    "confirmed": "processing",
    "processing": "ready",
    "ready": "out_for_delivery",
}
# Mirrors canCancelVendorOrder on mobile — cancellation is only offered before prep starts.
VENDOR_STATUS_CANCELLABLE_FROM = {"pending", "confirmed"}


def slugify(value: str) -> str:
    return (
        value.strip()
        .lower()
        .replace("&", " and ")
        .replace("/", " ")
        .replace("'", "")
    )


def normalize_slug(value: str) -> str:
    cleaned = "".join(char if char.isalnum() else "-" for char in slugify(value))
    collapsed = "-".join(segment for segment in cleaned.split("-") if segment)
    return collapsed[:80] or f"store-{uuid.uuid4().hex[:8]}"


def generate_store_id() -> str:
    return f"store-{uuid.uuid4().hex[:10]}"


def generate_product_id() -> str:
    return f"vendor-product-{uuid.uuid4().hex[:12]}"


def normalize_list(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    cleaned = [value.strip() for value in values if value and value.strip()]
    return cleaned or None


def filter_reserved_placement_tags(
    tags: list[str] | None, reserved: set[str]
) -> list[str] | None:
    """Pure filtering logic, unit-testable without a DB session — see
    _strip_reserved_placement_tags for why this exists."""
    if not tags:
        return tags
    filtered = [tag for tag in tags if tag not in reserved]
    return filtered or None


def _strip_reserved_placement_tags(
    db: Session, tags: list[str] | None, already: list[str] | None = None
) -> list[str] | None:
    """Campaign/deal-hub membership is inferred from placement_tags matching a
    campaign slug (see campaign_service._resolve_campaign_products and
    deal_catalog_service) — without this, a vendor could self-insert into any
    curated campaign or the deals hub just by tagging their own product,
    bypassing the opt-in review flow entirely. "popular" is likewise ODOS's to
    give. Tags the product already carries stay, so a seller's edit doesn't
    undo what ODOS put there."""
    if not tags:
        return tags
    reserved = {"popular", *db.scalars(select(MerchandisingCampaign.slug))}
    return filter_reserved_placement_tags(tags, reserved - set(already or []))


def build_discount(price: int, old_price: int | None) -> str | None:
    if old_price is None or old_price <= 0 or old_price <= price:
        return None
    percentage = round(((old_price - price) / old_price) * 100)
    return f"{percentage}% off"


def build_unique_store_slug(db: Session, title: str, store_id: str | None = None) -> str:
    base_slug = normalize_slug(title)
    candidate = base_slug
    suffix = 1

    while True:
        existing = db.scalar(select(Store).where(Store.slug == candidate))
        if not existing or existing.id == store_id:
            return candidate
        suffix += 1
        candidate = f"{base_slug}-{suffix}"


def _dispatch_vendor_application_pending_email(
    *,
    user: User,
    application: VendorApplication,
) -> None:
    try:
        send_vendor_application_pending_email(
            to_email=user.email,
            to_name=user.full_name,
            store_name=application.store_name,
            business_category=application.business_category,
            submitted_at_label=(
                application.submitted_at or application.created_at or datetime.now(UTC)
            ).strftime("%d %b %Y, %I:%M %p UTC"),
        )
    except Exception:
        logger.exception(
            "Failed to send vendor application pending email to %s",
            user.email,
        )


def _dispatch_admin_vendor_application_alert(
    db: Session,
    *,
    user: User,
    application: VendorApplication,
) -> None:
    admins = list_admins_with_feature(db, "vendors")
    for admin in admins:
        if not admin.email:
            continue
        try:
            send_admin_vendor_application_email(
                to_email=admin.email,
                to_name=admin.full_name,
                store_name=application.store_name,
                business_category=application.business_category,
                applicant_name=user.full_name or user.email,
                city=application.city,
                region=application.region,
                submitted_at_label=(
                    application.submitted_at or application.created_at or datetime.now(UTC)
                ).strftime("%d %b %Y, %I:%M %p UTC"),
                application_id=str(application.id),
                admin_panel_url=settings.admin_panel_url,
            )
        except Exception:
            logger.exception(
                "Failed to send admin vendor-application alert to %s",
                admin.email,
            )

    notify_admins_by_sms(
        db,
        feature="vendors",
        message=(
            f"ODOS: {user.full_name or user.email} submitted a vendor application for "
            f"{application.store_name}. Review in the admin panel."
        ),
    )




def _dispatch_vendor_application_approved_email(
    *,
    user: User,
    application: VendorApplication,
) -> None:
    try:
        send_vendor_application_approved_email(
            to_email=user.email,
            to_name=user.full_name,
            store_name=application.store_name,
        )
    except Exception:
        logger.exception(
            "Failed to send vendor application approved email to %s",
            user.email,
        )




def get_market(db: Session, market_id: str | None) -> Market | None:
    if not market_id:
        return None

    market = db.scalar(
        select(Market).where(
            Market.id == market_id,
            Market.is_active.is_(True),
        )
    )
    if not market:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The selected market was not found.",
        )

    return market


def get_vendor_application(db: Session, user: User) -> VendorApplication | None:
    return db.scalar(
        select(VendorApplication).where(VendorApplication.user_id == user.id)
    )




def serialize_vendor_profile(
    *,
    user: User,
    application: VendorApplication,
    store: Store | None,
) -> VendorProfileRead:
    return VendorProfileRead(
        id=str(user.id),
        user_id=user.id,
        status=user.vendor_status,
        business_name=application.business_name,
        business_category=application.business_category,
        business_description=application.business_description,
        phone_number=application.phone_number,
        whatsapp_number=application.whatsapp_number,
        created_at=application.created_at,
        store_id=store.id if store else None,
        store_name=store.title if store else application.store_name,
        rejection_reason=user.vendor_rejection_reason or application.rejection_reason,
    )


def serialize_vendor_store(store: Store) -> VendorStoreRead:
    return VendorStoreRead(
        id=store.id,
        vendor_id=str(store.vendor_user_id),
        name=store.title,
        slug=store.slug,
        description=store.description or "",
        category=store.category or "",
        audience_slugs=store.audience_slugs,
        market_id=store.market_id,
        market_slug=store.market_slug,
        location=store.address,
        phone=store.phone,
        email=store.email,
        contact_public=bool(store.contact_public),
        contact_confirmed_at=store.contact_confirmed_at,
        latitude=store.latitude,
        longitude=store.longitude,
        instagram_url=store.instagram_url,
        facebook_url=store.facebook_url,
        tiktok_url=store.tiktok_url,
        twitter_url=store.twitter_url,
        whatsapp_url=store.whatsapp_url,
        website_url=store.website_url,
        region=store.region or "",
        city=store.city or "",
        banner_image_url=store.image_banner_url,
        logo_image_url=store.image_url,
        status=store.status,
        # What the dashboard should show this vendor. Products is the fallback
        # for a store written before offerings existed, matching the column's
        # own server default.
        offerings=list(store.offerings or ["products"]),
        provider_verification=store.provider_verification or "unverified",
        is_on_vacation=store.is_on_vacation,
        vacation_message=store.vacation_message,
        business_hours=store.business_hours,
        verification_status=store.verification_status or "unverified",
        verified_at=store.verified_at,
        has_business_certificate=bool((store.business_certificate_key or "").strip()),
    )


def serialize_vendor_product(
    product: Product,
    *,
    reserved_stock: int | None = None,
) -> VendorProductRead:
    on_hand = int(product.stock or 0)
    reserved = int(reserved_stock or 0)
    return VendorProductRead(
        id=product.id,
        store_id=product.store_id or "",
        vendor_id=str(product.vendor_user_id),
        name=product.title,
        description=product.description or "",
        category=product.category or "",
        category_slug=(product.category_slugs or [None])[0],
        subcategory=product.subcategory,
        price=product.price,
        old_price=product.old_price,
        discount=product.discount,
        stock=on_hand,
        reserved_stock=reserved,
        available_stock=max(0, on_hand - reserved),
        image_key=product.image_key,
        image_url=product.image_url,
        image_urls=product.image_urls,
        placement_tags=product.placement_tags,
        color_options=product.color_options,
        size_options=product.size_options,
        specifications=product.specifications,
        is_returnable=product.is_returnable,
        package_size=product.package_size or "small",
        is_negotiable=bool(product.is_negotiable),
        min_acceptable_price=product.min_acceptable_price,
        negotiation_max_quantity=product.negotiation_max_quantity,
        negotiation_note=product.negotiation_note,
        status=product.status,
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


def broadcast_catalog_product_change(
    product: Product,
    *,
    status: str | None = None,
    is_active: bool | None = None,
) -> None:
    from app.core.cache import invalidate_catalog_product

    invalidate_catalog_product(product.id)
    realtime_manager.broadcast_event_sync(
        "catalog.product.changed",
        {
            "product_id": product.id,
            "store_id": product.store_id,
            "status": status if status is not None else product.status,
            "is_active": is_active if is_active is not None else product.is_active,
            "category": product.category,
            "subcategory": product.subcategory,
            "audience_slug": product.audience_slug,
            "section": product.section,
        },
    )


def broadcast_catalog_store_change(store: Store) -> None:
    from app.core.cache import invalidate_catalog_store

    invalidate_catalog_store(store.id)
    realtime_manager.broadcast_event_sync(
        "catalog.store.changed",
        {
            "store_id": store.id,
            "status": store.status,
            "market_slug": store.market_slug,
            "category": store.category,
            "audience_slugs": store.audience_slugs,
            "is_on_vacation": store.is_on_vacation,
        },
    )


def _matching_vendor_items(db: Session, user: User, order: Order) -> list:
    matching_items = []
    for item in order.items:
        owns_item = item.vendor_user_id == user.id
        if not owns_item:
            owns_item = db.scalar(
                select(Product.id).where(
                    Product.id == item.product_id,
                    Product.vendor_user_id == user.id,
                )
            )
        if owns_item:
            matching_items.append(item)
    return matching_items


def _settled_order_ids(db: Session, user: User, order_ids: list) -> set:
    return set(
        db.scalars(
            select(VendorWalletTransaction.order_id).where(
                VendorWalletTransaction.vendor_user_id == user.id,
                VendorWalletTransaction.order_id.in_(order_ids),
                VendorWalletTransaction.kind == "sale_settlement",
            )
        )
    )


def _order_earnings_fields(user: User, order: Order, settled_ids: set) -> dict[str, float | bool | str | None]:
    allocation = vendor_allocation_map(order, vendor_scope={user.id}).get(user.id)
    if not allocation:
        return {
            "gross_amount": None,
            "commission_amount": None,
            "net_amount": None,
            "is_settled": False,
            "currency": "GHS",
        }

    return {
        "gross_amount": allocation["gross_amount"],
        "commission_amount": allocation["commission_amount"],
        "net_amount": allocation["net_amount"],
        "is_settled": order.id in settled_ids,
        "currency": "GHS",
    }


def _rider_display_name(full_name: str | None) -> str | None:
    parts = (full_name or "").split()
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0].upper()}."


def vendor_delivery_summaries(
    db: Session, user: User, order_ids: list
) -> dict:
    """order_id -> VendorOrderDeliveryRead for this vendor's stores, in three
    queries whatever the number of orders (deliveries, couriers, riders).

    Per order: the latest delivery that wasn't cancelled, else the latest.
    """
    from app.models import ACTIVE_STATUSES, Courier, Delivery
    from app.schemas.vendor import VendorOrderDeliveryRead
    from app.services.delivery_dispatch_service import search_ran_out
    from app.services.delivery_steps import shop_step_label
    from app.services.delivery_views import vendor_code_fields

    if not order_ids:
        return {}
    store_ids = select(Store.id).where(Store.vendor_user_id == user.id)
    deliveries = db.scalars(
        select(Delivery)
        .where(Delivery.order_id.in_(order_ids), Delivery.vendor_id.in_(store_ids))
        .order_by(Delivery.created_at.desc(), Delivery.id.desc())
    ).all()
    chosen: dict = {}
    for delivery in deliveries:
        current = chosen.get(delivery.order_id)
        if current is None or (current.status == "cancelled" and delivery.status != "cancelled"):
            chosen[delivery.order_id] = delivery
    courier_ids = {d.courier_id for d in chosen.values() if d.courier_id}
    couriers = (
        {c.id: c for c in db.scalars(select(Courier).where(Courier.id.in_(courier_ids))).all()}
        if courier_ids
        else {}
    )
    rider_ids = {c.user_id for c in couriers.values()}
    riders = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(rider_ids))).all()}
        if rider_ids
        else {}
    )
    result = {}
    for order_id, delivery in chosen.items():
        courier = couriers.get(delivery.courier_id) if delivery.courier_id else None
        rider = riders.get(courier.user_id) if courier else None
        holding = delivery.status in ACTIVE_STATUSES
        result[order_id] = VendorOrderDeliveryRead(
            id=delivery.id,
            status=delivery.status,
            fleet=delivery.fleet,
            rider_name=_rider_display_name(rider.full_name) if rider else None,
            rider_phone=rider.phone_number if rider and holding else None,
            vehicle_type=getattr(courier.vehicle_type, "value", courier.vehicle_type)
            if courier
            else None,
            accepted_at=delivery.accepted_at,
            picked_up_at=delivery.picked_up_at,
            delivered_at=delivery.delivered_at,
            step_label=shop_step_label(delivery.status),
            can_ask_again=search_ran_out(db, delivery),
            **vendor_code_fields(db, delivery),
        )
    return result


def _serialize_vendor_order(
    db: Session, user: User, order: Order, delivery_map: dict | None = None, settled_ids: set | None = None
) -> VendorOrderRead | None:
    matching_items = _matching_vendor_items(db, user, order)
    if not matching_items:
        return None

    if settled_ids is None:
        settled_ids = _settled_order_ids(db, user, [order.id])
    earnings = _order_earnings_fields(user, order, settled_ids)

    # A vendor sees their own package's state, never the order roll-up. On a
    # shared order the roll-up reports the *slowest* shop, so showing it here
    # would tell a vendor who dispatched an hour ago that their items are
    # still being packed — and the app's "mark next stage" button would offer
    # the wrong next step.
    package = next(
        (p for p in order.packages if p.vendor_user_id == user.id),
        None,
    )
    vendor_status = package.vendor_status if package else order.vendor_status
    delivery_status = package.delivery_status if package else order.delivery_status

    return VendorOrderRead(
        id=order.id,
        order_number=order.order_number,
        customer_name=order.address_full_name,
        customer_phone=order.address_phone,
        delivery_method=order.delivery_method,
        address_street=order.address_street,
        address_city=order.address_city,
        address_region=order.address_region,
        address_line=order.address_line,
        payment_label=order.payment_label,
        product_count=sum(item.quantity for item in matching_items),
        total_amount=round(sum(item.line_total for item in matching_items), 2),
        gross_amount=earnings["gross_amount"],
        commission_amount=earnings["commission_amount"],
        net_amount=earnings["net_amount"],
        is_settled=bool(earnings["is_settled"]),
        currency=str(earnings["currency"]),
        status=vendor_status,
        delivery_status=delivery_status,
        delivery_problem_reason=(
            package.delivery_problem_reason if package else order.delivery_problem_reason
        ),
        delivery_instructions=order.delivery_instructions,
        reschedule_requested_at=(
            package.reschedule_requested_at if package else order.reschedule_requested_at
        ),
        reschedule_note=package.reschedule_note if package else order.reschedule_note,
        dispatch_photo_url=(
            package.dispatch_photo_url if package else order.dispatch_photo_url
        ),
        departure_notified_at=(
            package.departure_notified_at if package else order.departure_notified_at
        ),
        package_id=package.id if package else None,
        package_number=package.package_number if package else 1,
        package_count=len([p for p in order.packages if p.vendor_status != "cancelled"]) or 1,
        delivery_fee=round(float(package.delivery_fee), 2) if package else 0.0,
        shop_delivery_share=round(float(package.shop_delivery_share or 0), 2) if package else 0.0,
        placed_at=order.placed_at,
        paid_at=order.paid_at,
        created_at=order.created_at,
        # Order-level on purpose: a cancellation request is made against the
        # whole order, so every vendor on it needs to see the same request.
        cancellation_status=order.cancellation_status or "none",
        cancellation_requested_at=order.cancellation_requested_at,
        cancellation_requested_role=order.cancellation_requested_role,
        cancellation_reason_code=order.cancellation_reason_code,
        cancellation_reason=order.cancellation_reason,
        refund_status=order.refund_status or "not_applicable",
        delivery=(
            delivery_map if delivery_map is not None
            else vendor_delivery_summaries(db, user, [order.id])
        ).get(order.id),
        deliver_on=order.deliver_on,
        ready_by=package.ready_by if package else None,
        ready_at=package.ready_at if package else None,
        odos_collects=bool(package and travels_together(order, package)),
        needs_customer_code=bool(package and is_waiting(order, package)),
        receiver_name=order.receiver_name,
        timeline=[
            OrderStatusEventRead.model_validate(event) for event in order.timeline if _is_ours(event, package)
        ],
        items=[
            VendorOrderItemRead(
                id=item.id,
                product_id=item.product_id,
                title=item.title,
                quantity=item.quantity,
                unit_price=item.unit_price,
                image_url=item.image_url,
                selected_color=item.selected_color,
                selected_size=item.selected_size,
            )
            for item in matching_items
        ],
    )




def list_vendor_orders_payloads(
    db: Session,
    user: User,
    *,
    include_unfulfillable: bool = False,
    include_paid_cancelled: bool = False,
    open_only: bool = False,
) -> list[VendorOrderRead]:
    """Orders this vendor may work on.

    Unpaid and closed orders are excluded by default. They are still real
    records — the shopper sees them, the admin desk sees them, reconciliation
    needs them — but a vendor queue is a to-do list, and an order nobody has
    paid for is not a job. One the shopper has asked to cancel stays in: the
    shop has to answer it. `include_unfulfillable` is for the places that are
    explicitly auditing rather than dispatching.
    """
    wanted = select(OrderItem.order_id).where(OrderItem.vendor_user_id == user.id).distinct()
    if open_only:
        # The reminder job asks every few minutes and has no use for finished orders.
        wanted = wanted.join(Order, Order.id == OrderItem.order_id).where(
            Order.status.not_in((*CLOSED_ORDER_STATUSES, "delivered", "completed"))
        )
    order_ids = list(db.scalars(wanted).all())
    if not order_ids:
        return []

    orders = list(
        db.scalars(
            select(Order)
            .options(
                selectinload(Order.items),
                selectinload(Order.user),
                selectinload(Order.timeline),
                selectinload(Order.packages),
            )
            .where(Order.id.in_(order_ids))
            .order_by(Order.placed_at.desc(), Order.created_at.desc())
        ).all()
    )

    payloads: list[VendorOrderRead] = []
    # Batched: one lookup for every order's delivery and payout, not one per order.
    delivery_map = vendor_delivery_summaries(db, user, order_ids)
    settled_ids = _settled_order_ids(db, user, order_ids)
    for order in orders:
        if (
            not include_unfulfillable
            and not order_is_fulfilment_eligible(order)
            and not order_awaits_cancellation_answer(order)
            and not (include_paid_cancelled and order_was_paid_then_cancelled(order))
        ):
            continue
        payload = _serialize_vendor_order(db, user, order, delivery_map, settled_ids)
        if payload:
            payloads.append(payload)

    return payloads


def get_vendor_order(db: Session, user: User, order_id: str) -> VendorOrderRead:
    require_vendor_access(user)
    order = db.scalar(
        select(Order)
        .options(
                selectinload(Order.items),
                selectinload(Order.user),
                selectinload(Order.timeline),
                selectinload(Order.packages),
            )
        .where(Order.id == order_id)
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found.",
        )

    payload = _serialize_vendor_order(db, user, order)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )
    return payload


def acknowledge_vendor_order(db: Session, user: User, order_id: str) -> VendorOrderRead:
    payload = get_vendor_order(db, user, order_id)
    existing = db.scalar(
        select(NotificationEvent.id).where(
            NotificationEvent.user_id == user.id,
            NotificationEvent.kind == "vendor_order_acknowledged",
            NotificationEvent.route_target_id == str(payload.id),
        )
    )
    if not existing:
        create_notification_event(
            db,
            user,
            kind="vendor_order_acknowledged",
            title="Order acknowledged",
            body=f"You acknowledged order #{payload.order_number}.",
            icon="checkmark-circle-outline",
            accent="success",
            action_label="View order",
            route_type="vendor_order",
            route_target_id=str(payload.id),
        )
        db.commit()
    return payload


#: "javascript:" and the like, which a page showing the link would run.
_OTHER_SCHEME = re.compile(r"(?!https?:)[a-z][a-z0-9+-]*:", re.IGNORECASE)


def _refuse_links_that_run(*links: str | None) -> None:
    for link in links:
        # Browsers skip blanks and control characters inside "java\nscript:".
        # People also write "@shop" and "instagram.com/shop", which are fine.
        if link and _OTHER_SCHEME.match(re.sub(r"[\x00-\x20]", "", link)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Links must start with https://.",
            )


def _refuse_contact_that_acts(phone: str | None, email: str | None) -> None:
    """Tapping these opens the shopper's dialler or mail. A network code such as
    *170# could move their money, and "?" writes the email for them. "%2A" is a
    star to a dialler too."""
    if phone and re.search(r"[*#%]", phone):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Enter a phone number shoppers can call."
        )
    if email and re.search(r"[?&]", email):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Enter an email address, like shop@example.com."
        )


def _application_text(value: str, missing: str) -> str:
    text = clean_person_name(value)
    if len(text) < 2:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=missing)
    return text


def _town(value: str) -> str:
    try:
        return clean_place_name(value)
    except ValueError as problem:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(problem)) from problem


async def submit_vendor_application(
    db: Session,
    user: User,
    *,
    business_name: str,
    business_category: str | None,
    business_description: str,
    phone_number: str,
    whatsapp_number: str | None,
    offerings: str | None = None,
    region: str,
    city: str,
    market_id: str | None,
    store_location: str | None,
    store_latitude: float | None,
    store_longitude: float | None,
    store_instagram_url: str | None,
    store_facebook_url: str | None,
    store_tiktok_url: str | None,
    store_twitter_url: str | None,
    store_whatsapp_url: str | None,
    store_website_url: str | None,
    store_name: str,
    store_description: str | None,
    ghana_card_number: str | None,
    business_registration_number: str | None,
    logo_image: UploadFile | None,
    banner_image: UploadFile | None,
    shop_image: UploadFile | None,
    business_certificate: UploadFile | None = None,
    service_category_ids: str | None = None,
    service_areas: str | None = None,
    service_location_modes: str | None = None,
    years_experience: str | None = None,
    qualifications: str | None = None,
    has_physical_premises: bool | None = None,
    portfolio_images: list[UploadFile] | None = None,
) -> VendorApplication:
    # Suspending marks the person and not the application, and a shop ODOS opened
    # for someone never had one. Applying must not be a way out of a suspension.
    if user.vendor_status == VendorStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your seller account is suspended. Contact ODOS support.",
        )
    existing = get_vendor_application(db, user)
    under_way = {VendorStatus.PENDING, VendorStatus.UNDER_REVIEW, VendorStatus.APPROVED}
    if user.vendor_status in under_way or (existing and existing.status in under_way):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A vendor application already exists for this account.",
        )

    get_market(db, market_id)

    business_name = _application_text(business_name, "Enter your business name.")
    store_name = _application_text(store_name, "Enter the name customers will see.")
    region = _application_text(region, "Choose your region.")
    city = _town(city)
    if len(business_description.strip()) < 20:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Say what your business does in at least 20 characters.",
        )
    phone_number = normalize_ghana_phone(phone_number)
    if not (-90 <= (store_latitude or 0) <= 90 and -180 <= (store_longitude or 0) <= 180):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="That map position isn't on the map.",
        )
    _refuse_links_that_run(
        store_instagram_url,
        store_facebook_url,
        store_tiktok_url,
        store_twitter_url,
        store_whatsapp_url,
        store_website_url,
    )

    wants = _parse_offerings(offerings)
    sells_products = "products" in wants
    offers_services = "services" in wants

    # Validated here rather than taken on trust: the form decides which
    # questions to ask, but it does not get to decide which answers count.
    categories = _resolve_service_categories(
        db, service_category_ids, required=offers_services
    )
    areas = _parse_list_field(service_areas, limit=MAX_SERVICE_AREAS, max_length=120)
    modes = _parse_location_modes(service_location_modes)
    years = _parse_years_experience(years_experience)
    credentials = _parse_list_field(
        qualifications, limit=MAX_QUALIFICATIONS, max_length=200
    )

    category = (business_category or "").strip()
    if sells_products and len(category) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose the category your products belong to.",
        )

    if offers_services:
        if not modes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Say where the work happens: at your place, the customer's, online, or agreed each time.",
            )
        # Someone who travels has to say how far. Where they only work from
        # their own premises or online, coverage is not a question worth
        # asking, and demanding it would just teach people to type anything.
        if ("customer" in modes or "agreed" in modes) and not areas:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="List the towns or areas you travel to.",
            )

    if existing:
        application = existing
        application.submitted_at = datetime.now(UTC)
    else:
        application = VendorApplication(user_id=user.id)
        db.add(application)

    application.status = VendorStatus.PENDING
    application.business_name = business_name.strip()
    # A services-only business has no shelf to sit on, so its primary trade
    # stands in for the product category. The column is NOT NULL and every
    # admin list reads it; a blank would be worse than the true answer.
    # The form posts a slug; admin screens and `stores.category` read a title.
    # Canonicalising here means one spelling reaches both, so a shop filed under
    # "hair-wigs" and a shopper browsing "Hair & Wigs" land in the same place.
    # An unrecognised value is kept as typed -- older clients post free text, and
    # approval creates the matching category rather than dropping the answer.
    application.business_category = (
        (canonical_category_title(db, category) or category)
        if category
        else categories[0].title
    )
    application.business_description = business_description.strip()
    application.phone_number = phone_number.strip()
    application.whatsapp_number = whatsapp_number.strip() if whatsapp_number else None
    application.offerings = wants
    application.service_category_ids = [c.slug for c in categories] or None
    application.service_areas = areas or None
    application.service_location_modes = modes or None
    application.years_experience = years
    application.qualifications = credentials or None
    application.has_physical_premises = has_physical_premises
    application.region = region.strip()
    application.city = city.strip()
    application.market_id = market_id.strip() if market_id else None
    application.store_location = store_location.strip() if store_location else None
    application.store_latitude = store_latitude
    application.store_longitude = store_longitude
    application.store_instagram_url = (
        store_instagram_url.strip() if store_instagram_url else None
    )
    application.store_facebook_url = (
        store_facebook_url.strip() if store_facebook_url else None
    )
    application.store_tiktok_url = store_tiktok_url.strip() if store_tiktok_url else None
    application.store_twitter_url = (
        store_twitter_url.strip() if store_twitter_url else None
    )
    application.store_whatsapp_url = (
        store_whatsapp_url.strip() if store_whatsapp_url else None
    )
    application.store_website_url = (
        store_website_url.strip() if store_website_url else None
    )
    application.store_name = store_name.strip()
    application.store_description = store_description.strip() if store_description else None
    application.ghana_card_number = normalise_ghana_card_number(ghana_card_number)
    application.business_registration_number = (
        business_registration_number.strip()
        if business_registration_number
        else None
    )
    application.rejection_reason = None
    application.reviewed_at = None

    if logo_image:
        remove_media_file(application.logo_image_url)
        application.logo_image_url = await save_image_upload(
            logo_image,
            folder="vendors/applications/logo",
        )
    if banner_image:
        remove_media_file(application.banner_image_url)
        application.banner_image_url = await save_image_upload(
            banner_image,
            folder="vendors/applications/banner",
        )
    if shop_image:
        remove_media_file(application.shop_image_url)
        application.shop_image_url = await save_image_upload(
            shop_image,
            folder="vendors/applications/shop",
        )

    if business_certificate is not None:
        # Private storage, and only the key is kept. A business certificate
        # carries a registered name and number, so it never gets a public URL
        # the way the logo and banner above do.
        application.business_certificate_key = await save_private_document_upload(
            business_certificate, "vendors/certificates"
        )
    if portfolio_images:
        # Replaces rather than appends: a resubmitted application sends the
        # whole set, and keeping the old files would leave the reviewer
        # looking at work the applicant has already withdrawn.
        for url in application.portfolio_image_urls or []:
            remove_media_file(url)
        application.portfolio_image_urls = (
            await save_image_uploads(
                portfolio_images[:MAX_PORTFOLIO_IMAGES],
                folder="vendors/applications/portfolio",
            )
            or None
        )

    user.vendor_status = VendorStatus.PENDING
    user.vendor_rejection_reason = None
    # Cleared here too. `serialize_vendor_profile` reads
    # `user.vendor_rejection_reason or application.rejection_reason`, so leaving
    # this behind showed a fresh, pending application the reason the last one was
    # turned down.
    application.rejection_reason = None
    if user.role == UserRole.VENDOR:
        user.role = UserRole.CUSTOMER

    db.commit()
    db.refresh(application)
    db.refresh(user)
    await run_in_threadpool(_dispatch_vendor_application_pending_email, user=user, application=application)
    await run_in_threadpool(_dispatch_admin_vendor_application_alert, db, user=user, application=application)

    return application


def fetch_my_vendor_application(db: Session, user: User) -> VendorApplication | None:
    return get_vendor_application(db, user)


def fetch_vendor_profile(db: Session, user: User) -> VendorProfileRead | None:
    application = get_vendor_application(db, user)
    if not application:
        return None

    store = get_vendor_store(db, user)
    return serialize_vendor_profile(user=user, application=application, store=store)


def fetch_vendor_dashboard(db: Session, user: User) -> VendorDashboardRead:
    require_vendor_access(user)

    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )

    products = list(
        db.scalars(select(Product).where(Product.vendor_user_id == user.id)).all()
    )
    orders = list_vendor_orders_payloads(db, user)
    wallet = db.scalar(
        select(VendorWallet).where(VendorWallet.vendor_user_id == user.id)
    )

    now = datetime.now(UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_orders = [
        order
        for order in orders
        if (order.placed_at or order.created_at) >= today_start
        and order.status in VENDOR_SALES_ORDER_STATUSES
    ]

    review_stats = db.execute(
        select(func.count(Review.id), func.avg(Review.rating))
        .join(Product, Product.id == Review.product_id)
        .where(
            Product.vendor_user_id == user.id,
            Review.is_hidden.is_(False),
        )
    ).one()
    review_count = int(review_stats[0] or 0)
    avg_rating = round(float(review_stats[1]), 2) if review_stats[1] is not None else None

    customer_keys = {
        (order.customer_phone or "").strip() or (order.customer_name or "").strip().lower()
        for order in orders
        if order.status not in VENDOR_CANCELLED_ORDER_STATUSES
        and (order.customer_phone or order.customer_name)
    }
    customer_keys.discard("")

    active_voucher_count = int(
        db.scalar(
            select(func.count(Voucher.id)).where(
                Voucher.scope == "store",
                Voucher.store_id == store.id,
                Voucher.owner_type == "vendor",
                Voucher.is_active.is_(True),
                Voucher.approval_status == "approved",
            )
        )
        or 0
    )

    return VendorDashboardRead(
        store_name=store.title,
        vendor_status=user.vendor_status,
        active_voucher_count=active_voucher_count,
        is_on_vacation=bool(store.is_on_vacation),
        total_products=len(products),
        active_products=sum(1 for product in products if product.status == "active"),
        pending_orders=sum(
            1 for order in orders if order.status in VENDOR_ACTIVE_ORDER_STATUSES
        ),
        processing_orders=sum(
            1 for order in orders if order.status in {"confirmed", "processing", "ready"}
        ),
        completed_orders=sum(1 for order in orders if order.status == "delivered"),
        cancelled_orders=sum(
            1 for order in orders if order.status in VENDOR_CANCELLED_ORDER_STATUSES
        ),
        total_sales=round(
            sum(
                order.total_amount
                for order in orders
                if order.status in VENDOR_SALES_ORDER_STATUSES
            ),
            2,
        ),
        today_sales=round(sum(order.total_amount for order in today_orders), 2),
        today_orders=len(today_orders),
        low_stock_count=sum(
            1
            for product in products
            if 0 < int(product.stock or 0) <= LOW_STOCK_THRESHOLD
        ),
        out_of_stock_count=sum(1 for product in products if int(product.stock or 0) <= 0),
        avg_rating=avg_rating,
        review_count=review_count,
        customer_count=len(customer_keys),
        available_balance=round(wallet.available_balance, 2) if wallet else 0,
        pending_withdrawal_balance=round(wallet.pending_withdrawal_balance, 2)
        if wallet
        else 0,
        lifetime_earnings=round(wallet.lifetime_earnings, 2) if wallet else 0,
        total_commission=round(wallet.total_commission, 2) if wallet else 0,
    )








def list_vendor_customers(
    db: Session,
    user: User,
    *,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> list[VendorCustomerRead]:
    require_vendor_access(user)
    orders = list_vendor_orders_payloads(db, user)
    buckets: dict[str, VendorCustomerRead] = {}
    epoch = datetime(1970, 1, 1, tzinfo=UTC)

    for order in orders:
        if order.status in VENDOR_CANCELLED_ORDER_STATUSES:
            continue

        phone = (order.customer_phone or "").strip()
        name = (order.customer_name or "").strip() or "Customer"
        # Prefer phone; fall back to name only when phone is missing.
        key = phone or f"name:{(name or 'customer').lower()}"
        if not key:
            continue

        existing = buckets.get(key)
        placed_at = order.placed_at or order.created_at
        spent = float(order.total_amount or 0)
        if existing is None:
            buckets[key] = VendorCustomerRead(
                customer_key=key,
                customer_name=name,
                customer_phone=phone or None,
                order_count=1,
                total_spent=round(spent, 2),
                last_order_at=placed_at,
                currency=order.currency or "GHS",
            )
            continue

        existing.order_count += 1
        existing.total_spent = round(existing.total_spent + spent, 2)
        if placed_at and (
            existing.last_order_at is None or placed_at > existing.last_order_at
        ):
            existing.last_order_at = placed_at
            existing.customer_name = name
            if phone:
                existing.customer_phone = phone

    def sort_key(item: VendorCustomerRead) -> tuple[datetime, float]:
        last = item.last_order_at
        if last is None:
            return (epoch, item.total_spent)
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (last, item.total_spent)

    customers = sorted(buckets.values(), key=sort_key, reverse=True)

    cleaned_query = (q or "").strip().lower()
    if cleaned_query:
        customers = [
            customer
            for customer in customers
            if cleaned_query in customer.customer_name.lower()
            or cleaned_query in (customer.customer_phone or "").lower()
        ]

    resolved_limit, resolved_offset = normalize_page_params(limit, offset)
    return customers[resolved_offset : resolved_offset + resolved_limit]


def list_vendor_products(
    db: Session,
    user: User,
    *,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> list[VendorProductRead]:
    require_vendor_access(user)
    resolved_limit, resolved_offset = normalize_page_params(limit, offset)

    statement = select(Product).where(Product.vendor_user_id == user.id)

    cleaned_query = (q or "").strip()
    if cleaned_query:
        pattern = f"%{cleaned_query}%"
        statement = statement.where(
            or_(
                Product.title.ilike(pattern),
                Product.description.ilike(pattern),
                Product.category.ilike(pattern),
            )
        )

    statement = (
        statement.order_by(Product.created_at.desc(), Product.title.asc())
        .offset(resolved_offset)
        .limit(resolved_limit)
    )
    products = list(db.scalars(statement).all())
    from app.services.inventory_service import compute_reserved_stock_map

    reserved_map = compute_reserved_stock_map(db, [product.id for product in products])
    return [
        serialize_vendor_product(
            product,
            reserved_stock=reserved_map.get(product.id, 0),
        )
        for product in products
    ]


def _require_product_offering(store) -> None:
    """Only a shop approved to sell products may list one (BIZ-015, decision D5).

    A provider approved after a *services* review could create products, which
    made them an unreviewed product seller. `offerings` is what the approval
    granted; a store from before offerings existed (NULL) sold products, so it
    still may -- matching how the store read treats it.
    """
    offerings = store.offerings if store.offerings is not None else ["products"]
    if "products" not in offerings:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your shop is approved for services only. Contact ODOS support to be "
                "reviewed for selling products."
            ),
        )


def _own_pictures(db: Session, user: User, urls: list[str]) -> list[str]:
    """The same pictures as stored, refusing any this seller never uploaded.

    A picture taken off a product is deleted from storage, so an address naming
    another shop's photo would let a seller delete it.
    """
    products = db.execute(
        select(Product.image_url, Product.image_urls).where(Product.vendor_user_id == user.id)
    )
    # By path, because apps send back the full address of a picture stored as "/uploads/...".
    mine = {
        urlparse(stored).path: stored
        for cover, gallery in products
        for stored in [cover, *(gallery or [])]
        if stored
    }
    try:
        return [mine[urlparse(url).path] for url in urls]
    except (KeyError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload the photo itself to use it on a product.",
        ) from None


async def create_vendor_product(
    db: Session,
    user: User,
    payload: VendorProductCreate,
    images: list[UploadFile] | None,
) -> VendorProductRead:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This vendor account does not have a managed store yet.",
        )
    _require_product_offering(store)
    named = _own_pictures(db, user, [payload.image_url] if payload.image_url else [])

    image_urls = await save_image_uploads(images, folder="products") or named
    primary_image_url = image_urls[0] if image_urls else None
    normalized_placement_tags = _strip_reserved_placement_tags(db, normalize_list(payload.placement_tags))
    (
        resolved_category,
        resolved_subcategory,
        category_slugs,
        subcategory_slugs,
    ) = resolve_product_taxonomy(
        db,
        category=payload.category,
        subcategory=payload.subcategory,
        category_slug=payload.category_slug,
    )
    product = Product(
        id=generate_product_id(),
        title=payload.name,
        description=payload.description,
        category=resolved_category,
        subcategory=resolved_subcategory,
        category_slugs=category_slugs,
        subcategory_slugs=subcategory_slugs,
        price=payload.price,
        old_price=payload.old_price,
        discount=build_discount(payload.price, payload.old_price),
        rating=None,
        reviews=None,
        image_key=payload.image_key,
        image_url=primary_image_url,
        image_urls=image_urls or None,
        placement_tags=normalized_placement_tags,
        color_options=normalize_list(payload.color_options),
        size_options=normalize_list(payload.size_options),
        specifications=normalize_list(payload.specifications),
        is_returnable=payload.is_returnable,
        package_size=payload.package_size,
        is_negotiable=bool(payload.is_negotiable),
        min_acceptable_price=payload.min_acceptable_price if payload.is_negotiable else None,
        negotiation_max_quantity=payload.negotiation_max_quantity if payload.is_negotiable else None,
        negotiation_note=(payload.negotiation_note or "").strip() or None,
        stock=0,
        status="pending",
        store_id=store.id,
        vendor_user_id=user.id,
        audience_slug=(store.audience_slugs or [None])[0],
        section=None,
        is_active=False,
    )
    db.add(product)
    db.flush()
    from app.services.inventory_service import record_stock_change

    if int(payload.stock or 0) > 0:
        record_stock_change(
            db,
            product,
            new_stock=int(payload.stock),
            reason="manual",
            note="Added with the product",
            actor=user,
        )
    db.commit()
    db.refresh(product)
    return await run_in_threadpool(_publish_vendor_product_change, db, user, product)


def _review_fingerprint(product: Product) -> tuple:
    """The parts of a product a moderator actually looks at.

    Title, description, imagery and taxonomy are what an approval is *about*. Price,
    stock, returnability and negotiation settings are commercial choices that belong to
    the vendor alone, so changing one must not cost them their listing.
    """
    return (
        product.title,
        product.description,
        product.category,
        product.subcategory,
        product.image_url,
        tuple(product.image_urls or ()),
    )


#: What a seller may empty by name. A blank field can't say it: older apps send
#: one for every list they never loaded.
CLEARABLE_PRODUCT_FIELDS = {
    "subcategory",
    "color_options",
    "size_options",
    "specifications",
    "min_acceptable_price",
    "negotiation_max_quantity",
    "negotiation_note",
}


def _picture_is_used(db: Session, url: str) -> bool:
    """A copy of a product shows the same pictures, and an order keeps the one it was bought with."""
    on_a_product = select(Product.id).where(
        or_(Product.image_url == url, Product.image_urls.contains([url]))
    )
    on_an_order = select(OrderItem.id).where(OrderItem.image_url == url)
    return bool(db.scalar(select(or_(on_a_product.exists(), on_an_order.exists()))))


def _hold_stock_for_count(db: Session, product: Product, stock_was: int | None) -> None:
    """Lock the count before it is replaced, and refuse one the seller hasn't seen.

    A shop that opened its list at 10 and took one off saved 9, even when six had
    been sold since: the sale was undone and the shop sold what it did not have.
    """
    db.refresh(product, attribute_names=["stock"], with_for_update=True)
    now = int(product.stock or 0)
    if stock_was is not None and now != stock_was:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The stock changed to {now} while you were editing, so your count wasn't saved. Check it and save again.",
        )


async def update_vendor_product(
    db: Session,
    user: User,
    product_id: str,
    payload: VendorProductUpdate,
    images: list[UploadFile] | None = None,
    clear: Collection[str] = (),
    stock_was: int | None = None,
) -> VendorProductRead:
    require_vendor_access(user)
    product = db.scalar(
        select(Product).where(
            Product.id == product_id,
            Product.vendor_user_id == user.id,
        )
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This product is no longer in your shop.",
        )

    if payload.stock is not None:
        # Before any photo is stored, and let go of while they are.
        _hold_stock_for_count(db, product, stock_was)
        db.commit()

    # Captured before anything is applied, so the comparison afterwards is against the
    # real previous state rather than against values already overwritten.
    review_snapshot_before = _review_fingerprint(product)

    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        data["title"] = data.pop("name")
    data.pop("status", None)
    next_stock = data.pop("stock", None)

    previous_image_urls = list(product.image_urls or ([] if not product.image_url else [product.image_url]))
    next_gallery_urls = normalize_list(data.pop("image_urls", None))
    if next_gallery_urls:
        next_gallery_urls = _own_pictures(db, user, next_gallery_urls)
    if data.get("image_url"):
        data["image_url"] = _own_pictures(db, user, [data["image_url"]])[0]

    next_placement_tags = data.pop("placement_tags", None)
    if next_placement_tags is not None:
        product.placement_tags = _strip_reserved_placement_tags(
            db, normalize_list(next_placement_tags), product.placement_tags
        )

    if "color_options" in data:
        product.color_options = normalize_list(data.pop("color_options"))

    if "size_options" in data:
        product.size_options = normalize_list(data.pop("size_options"))

    if "specifications" in data:
        product.specifications = normalize_list(data.pop("specifications"))

    category_slug = data.pop("category_slug", None)
    if "category" in data or "subcategory" in data or category_slug or "subcategory" in clear:
        next_category = data.get("category", product.category or "")
        next_subcategory = (
            None if "subcategory" in clear else data.get("subcategory", product.subcategory)
        )
        (
            resolved_category,
            resolved_subcategory,
            category_slugs,
            subcategory_slugs,
        ) = resolve_product_taxonomy(
            db,
            category=next_category or "",
            subcategory=next_subcategory,
            category_slug=category_slug,
        )
        product.category = resolved_category
        product.subcategory = resolved_subcategory
        product.category_slugs = category_slugs
        product.subcategory_slugs = subcategory_slugs
        data.pop("category", None)
        data.pop("subcategory", None)

    # The route builds `VendorProductUpdate` by passing every Form field
    # explicitly, so a field the vendor did not touch still arrives as None and
    # `exclude_unset` does not drop it. Writing that None into a NOT NULL column
    # is a 500: a PATCH that only flips one switch was nulling `title` and
    # failing outright. None means "leave alone" for any column that cannot
    # hold it.
    non_nullable = {
        column.key
        for column in Product.__table__.columns
        if not column.nullable and column.key not in {"id"}
    }
    for key in [k for k, v in data.items() if v is None and k in non_nullable]:
        data.pop(key)
    if data.get("title", "__keep__") is None:
        data.pop("title")

    # The negotiation floor is nullable, so the rule above does not cover it:
    # silently wiping a vendor's minimum because they edited the title would be
    # worse than making them turn negotiation off to clear it.
    for key in ("min_acceptable_price", "negotiation_max_quantity", "negotiation_note"):
        if key in data and data[key] is None:
            data.pop(key)

    # Turning negotiation off retires the private floor with it, so a product
    # switched back on later cannot quietly inherit an old, forgotten minimum.
    if data.get("is_negotiable") is False:
        data["min_acceptable_price"] = None
        data["negotiation_max_quantity"] = None

    for key, value in data.items():
        setattr(product, key, value)
    for key in CLEARABLE_PRODUCT_FIELDS.intersection(clear) - {"subcategory"}:
        setattr(product, key, None)

    removed_urls: list[str] = []
    uploaded_image_urls = await save_image_uploads(images, folder="products")
    if next_gallery_urls is not None or uploaded_image_urls:
        merged_gallery = (next_gallery_urls or []) + uploaded_image_urls
        product.image_urls = merged_gallery or None
        product.image_url = merged_gallery[0] if merged_gallery else None
        if not merged_gallery and "image_url" in data:
            product.image_url = data["image_url"]

        removed_urls = [
            url for url in previous_image_urls if url and url not in (merged_gallery or [])
        ]

    product.discount = build_discount(product.price, product.old_price)
    if product.store_id:
        store = db.scalar(select(Store).where(Store.id == product.store_id))
        if store:
            product.audience_slug = (store.audience_slugs or [product.audience_slug])[0]

    # Only content changes go back for review. Re-reviewing every edit meant a vendor who
    # corrected a price, adjusted stock or flipped a setting took their own live product
    # offline until an admin happened to look at it — a penalty for routine shop-keeping,
    # and the reason enabling price negotiation un-published the product it was enabled on.
    #
    # A suspended product stays suspended regardless: that is a moderation decision, not a
    # state a vendor may edit their way out of.
    content_changed = _review_fingerprint(product) != review_snapshot_before
    if product.status != "suspended":
        if content_changed:
            product.status = "pending"
            product.is_active = False
        elif product.status == "pending":
            # Still awaiting its first approval. A settings tweak does not grant it.
            product.is_active = False

    if next_stock is not None:
        from app.services.inventory_service import record_stock_change

        _hold_stock_for_count(db, product, stock_was)
        record_stock_change(
            db,
            product,
            new_stock=int(next_stock),
            reason="manual",
            actor=user,
        )

    db.commit()
    return await run_in_threadpool(_after_product_update, db, user, product, removed_urls)


def _after_product_update(db: Session, user: User, product: Product, removed_urls: list[str]) -> VendorProductRead:
    # Only once the product is saved without them.
    for removed_url in removed_urls:
        if not _picture_is_used(db, removed_url):
            remove_media_file(removed_url)
    db.refresh(product)
    # After the commit: a shopper watching this price hears about a drop now,
    # not at the next scheduled sweep. Never raises.
    from app.services.shopper_alerts_service import notify_price_drop

    notify_price_drop(db, product.id)
    db.refresh(product)
    return _publish_vendor_product_change(db, user, product)


def delete_vendor_product(db: Session, user: User, product_id: str) -> None:
    require_vendor_access(user)
    product = db.scalar(
        select(Product).where(
            Product.id == product_id,
            Product.vendor_user_id == user.id,
        )
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This product is no longer in your shop.",
        )

    deleted_store_id = product.store_id
    deleted_category = product.category
    deleted_subcategory = product.subcategory
    deleted_audience_slug = product.audience_slug
    deleted_section = product.section
    db.delete(product)
    db.commit()
    from app.core.cache import invalidate_catalog_product

    invalidate_catalog_product(product_id)
    realtime_manager.broadcast_event_sync(
        "catalog.product.changed",
        {
            "product_id": product_id,
            "store_id": deleted_store_id,
            "status": "deleted",
            "is_active": False,
            "category": deleted_category,
            "subcategory": deleted_subcategory,
            "audience_slug": deleted_audience_slug,
            "section": deleted_section,
        },
    )


VENDOR_SELF_SERVICE_PRODUCT_STATUSES = {"active", "hidden"}
VENDOR_RELISTABLE_STATUSES = {"hidden", "out_of_stock"}


def _publish_vendor_product_change(db: Session, user: User, product: Product) -> VendorProductRead:
    broadcast_catalog_product_change(product)
    serialized_product = serialize_vendor_product(product)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.product.updated",
        serialized_product.model_dump(mode="json"),
    )
    dashboard = fetch_vendor_dashboard(db, user)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.dashboard.updated",
        dashboard.model_dump(mode="json"),
    )
    return serialized_product


def update_vendor_product_status(
    db: Session,
    user: User,
    product_id: str,
    next_status: str,
) -> VendorProductRead:
    require_vendor_access(user)
    normalized_status = next_status.strip().lower()
    if normalized_status not in VENDOR_SELF_SERVICE_PRODUCT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Status must be active or hidden.",
        )

    product = db.scalar(
        select(Product).where(
            Product.id == product_id,
            Product.vendor_user_id == user.id,
        )
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This product is no longer in your shop.",
        )

    if product.status == "suspended":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Suspended products can't be updated from the app.",
        )

    _apply_vendor_self_service_status(product, normalized_status)

    db.commit()
    db.refresh(product)
    return _publish_vendor_product_change(db, user, product)


def _apply_vendor_self_service_status(product: Product, normalized_status: str) -> None:
    """The one rule for a vendor hiding or re-showing their own product.

    Used by the single and the bulk endpoint alike. The bulk path used to
    have its own copy that only checked stock, so `PATCH /vendor/products/bulk
    {"status": "active"}` turned a `pending` product -- never reviewed, or
    sent back for review by a content edit -- live (BIZ-014). A vendor may
    only re-show what they themselves hid or what sold out; approval is the
    admin's.
    """
    if product.status == "suspended":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{product.title} is suspended and can't be changed from the app.",
        )
    if normalized_status == "hidden":
        if product.status not in {"active", "hidden", "out_of_stock"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Only live or out-of-stock products can be hidden ({product.title} is awaiting review).",
            )
        if product.status != "hidden":
            product.hidden_by = "vendor"
        product.status = "hidden"
        product.is_active = False
        return
    if product.status == "hidden" and getattr(product, "hidden_by", None) == "admin":
        # Hidden by ODOS moderation, not by the vendor: re-showing it would
        # undo the moderator's decision. It comes back through review.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{product.title} was hidden by ODOS. Edit it and it goes back for review.",
        )
    if product.status == "active":
        product.is_active = True
        return
    if product.status not in VENDOR_RELISTABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{product.title} is awaiting review and can't be published until it is approved.",
        )
    if int(product.stock or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Increase stock before republishing {product.title}.",
        )
    product.status = "active"
    product.is_active = True
    product.hidden_by = None


def patch_vendor_product_stock(
    db: Session,
    user: User,
    product_id: str,
    stock: int,
    *,
    stock_was: int | None = None,
) -> VendorProductRead:
    from app.services.inventory_service import (
        compute_reserved_stock_map,
        record_stock_change,
    )

    require_vendor_access(user)
    product = db.scalar(
        select(Product).where(
            Product.id == product_id,
            Product.vendor_user_id == user.id,
        )
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This product is no longer in your shop.",
        )

    if product.status == "suspended":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Suspended products can't be updated from the app.",
        )

    _hold_stock_for_count(db, product, stock_was)
    record_stock_change(
        db,
        product,
        new_stock=stock,
        reason="manual",
        actor=user,
    )
    db.commit()
    db.refresh(product)
    reserved = compute_reserved_stock_map(db, [product.id]).get(product.id, 0)
    result = serialize_vendor_product(product, reserved_stock=reserved)
    # Keep realtime payload aligned with serialize helper used elsewhere.
    broadcast_catalog_product_change(product)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.product.updated",
        result.model_dump(mode="json"),
    )
    dashboard = fetch_vendor_dashboard(db, user)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.dashboard.updated",
        dashboard.model_dump(mode="json"),
    )
    return result


def bulk_update_vendor_products(
    db: Session,
    user: User,
    *,
    product_ids: list[str],
    stock: int | None = None,
    next_status: str | None = None,
) -> list[VendorProductRead]:
    from app.services.inventory_service import (
        compute_reserved_stock_map,
        record_stock_change,
    )

    require_vendor_access(user)
    unique_ids = list(dict.fromkeys([pid.strip() for pid in product_ids if pid.strip()]))
    if not unique_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select at least one product.",
        )
    if len(unique_ids) > 50:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can update at most 50 products at once.",
        )

    products = list(
        db.scalars(
            select(Product).where(
                Product.vendor_user_id == user.id,
                Product.id.in_(unique_ids),
            )
        ).all()
    )
    if len(products) != len(unique_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more products were not found in your catalog.",
        )

    normalized_status = (next_status or "").strip().lower() or None
    if normalized_status and normalized_status not in {"active", "hidden"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bulk status may only be active or hidden.",
        )

    for product in products:
        if product.status == "suspended":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{product.title} is suspended and can't be bulk-updated.",
            )
        if stock is not None:
            record_stock_change(
                db,
                product,
                new_stock=stock,
                reason="bulk",
                actor=user,
            )
        if normalized_status:
            # Same rule as the single-product route (BIZ-014).
            _apply_vendor_self_service_status(product, normalized_status)

    db.commit()
    for product in products:
        db.refresh(product)
        broadcast_catalog_product_change(product)

    reserved_map = compute_reserved_stock_map(db, [product.id for product in products])
    results = [
        serialize_vendor_product(product, reserved_stock=reserved_map.get(product.id, 0))
        for product in products
    ]
    for result in results:
        realtime_manager.publish_user_event_sync(
            str(user.id),
            "vendor.product.updated",
            result.model_dump(mode="json"),
        )
    dashboard = fetch_vendor_dashboard(db, user)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.dashboard.updated",
        dashboard.model_dump(mode="json"),
    )
    return results


def list_vendor_product_inventory_movements(
    db: Session,
    user: User,
    product_id: str,
    *,
    limit: int | None = None,
    offset: int | None = None,
) -> list[VendorInventoryMovementRead]:
    from app.models import InventoryMovement

    require_vendor_access(user)
    product = db.scalar(
        select(Product).where(
            Product.id == product_id,
            Product.vendor_user_id == user.id,
        )
    )
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This product is no longer in your shop.",
        )

    resolved_limit, resolved_offset = normalize_page_params(limit, offset)
    rows = list(
        db.scalars(
            select(InventoryMovement)
            .where(InventoryMovement.product_id == product_id)
            .order_by(InventoryMovement.created_at.desc())
            .offset(resolved_offset)
            .limit(resolved_limit)
        ).all()
    )
    return [
        VendorInventoryMovementRead(
            id=row.id,
            product_id=row.product_id,
            delta=row.delta,
            stock_after=row.stock_after,
            reason=row.reason,
            reference_type=row.reference_type,
            reference_id=row.reference_id,
            note=row.note,
            created_at=row.created_at,
            created_by_user_id=row.created_by_user_id,
        )
        for row in rows
    ]


def list_vendor_inventory_feed(
    db: Session,
    user: User,
    *,
    limit: int | None = None,
    offset: int | None = None,
) -> list[VendorInventoryFeedRead]:
    """Recent stock movements across the whole catalog.

    The per-product history answers "what happened to this SKU?", which only
    helps once the vendor already suspects a particular line. This answers the
    question they actually arrive with — "why is my stock wrong?" — where the
    culprit is usually a sale, a return or a bulk edit they have to find first.

    Ownership is anchored on `Product.vendor_user_id` rather than the
    movement's own `vendor_user_id`, which is nullable and left unset by
    system-generated rows; filtering on it directly would quietly hide exactly
    the automatic movements this feed exists to explain.
    """
    from app.models import InventoryMovement

    require_vendor_access(user)
    resolved_limit, resolved_offset = normalize_page_params(limit, offset)

    rows = db.execute(
        select(
            InventoryMovement.id,
            InventoryMovement.product_id,
            Product.title.label("product_title"),
            InventoryMovement.delta,
            InventoryMovement.stock_after,
            InventoryMovement.reason,
            InventoryMovement.note,
            InventoryMovement.created_at,
        )
        .join(Product, InventoryMovement.product_id == Product.id)
        .where(Product.vendor_user_id == user.id)
        .order_by(InventoryMovement.created_at.desc())
        .offset(resolved_offset)
        .limit(resolved_limit)
    ).all()

    return [
        VendorInventoryFeedRead(
            id=row.id,
            product_id=row.product_id,
            product_title=row.product_title or row.product_id,
            delta=row.delta,
            stock_after=row.stock_after,
            reason=row.reason,
            note=row.note,
            created_at=row.created_at,
        )
        for row in rows
    ]


def _join_own_package(statement, user: User):
    """Joins this shop's package, with the stage its part of the order is at.

    `Order.vendor_status` is the whole order's: with two shops on it, a package this
    shop had cancelled still counted as sold once the other shop delivered.
    """
    statement = statement.outerjoin(
        OrderPackage,
        and_(OrderPackage.order_id == Order.id, OrderPackage.vendor_user_id == user.id),
    )
    return statement, func.coalesce(OrderPackage.vendor_status, Order.vendor_status)


def list_vendor_product_performance(
    db: Session,
    user: User,
    *,
    days: int = 30,
) -> list[VendorProductPerformanceRead]:
    """Units and revenue per SKU over the last `days`.

    The dashboard's `top_products` answers "what are my best five?". The
    Products and Stock screens need a different question — "how is *this* row
    doing?" — for every row on screen, so this returns one entry per product
    sold in the window with no cap.

    Counted against VENDOR_SALES_ORDER_STATUSES rather than `delivered` alone,
    so the figures agree with the sales totals the vendor sees elsewhere and
    recent demand is not undercounted while orders are still in transit.
    """
    require_vendor_access(user)

    window_days = max(1, min(int(days), 365))
    period_start = datetime.now(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(days=window_days - 1)

    statement, stage = _join_own_package(
        select(
            OrderItem.product_id,
            func.sum(OrderItem.quantity).label("units_sold"),
            func.sum(OrderItem.line_total).label("gross_sales"),
            func.count(func.distinct(OrderItem.order_id)).label("order_count"),
            func.max(func.coalesce(Order.placed_at, Order.created_at)).label("last_sold_at"),
        ).join(Order, OrderItem.order_id == Order.id),
        user,
    )
    rows = db.execute(
        statement.where(
            OrderItem.vendor_user_id == user.id,
            stage.in_(VENDOR_SALES_ORDER_STATUSES),
            func.coalesce(Order.placed_at, Order.created_at) >= period_start,
            OrderItem.product_id.is_not(None),
        )
        .group_by(OrderItem.product_id)
    ).all()

    return [
        VendorProductPerformanceRead(
            product_id=str(row.product_id),
            units_sold=int(row.units_sold or 0),
            gross_sales=round(float(row.gross_sales or 0), 2),
            order_count=int(row.order_count or 0),
            last_sold_at=row.last_sold_at,
        )
        for row in rows
    ]


def list_vendor_orders(
    db: Session,
    user: User,
    *,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    queue: str | None = None,
) -> list[VendorOrderRead]:
    require_vendor_access(user)
    # The Orders page also lists orders the shopper cancelled after paying, so
    # the vendor can see what happened. Sales figures and reminders, which use
    # list_vendor_orders_payloads directly, still leave them out.
    orders = list_vendor_orders_payloads(db, user, include_paid_cancelled=True)

    cleaned_query = (q or "").strip().lower()
    if cleaned_query:
        orders = [
            order
            for order in orders
            if cleaned_query in (order.order_number or "").lower()
            or cleaned_query in (order.customer_name or "").lower()
            or cleaned_query in (order.customer_phone or "").lower()
        ]

    # Optional, so existing callers keep the newest-first list they had. With
    # a queue the page is filtered and ordered before slicing, which is what
    # lets the web load the next page as the vendor scrolls.
    if queue:
        from app.controllers.vendor.insights import filter_and_sort_by_queue

        orders = filter_and_sort_by_queue(orders, queue)

    resolved_limit, resolved_offset = normalize_page_params(limit, offset)
    return orders[resolved_offset : resolved_offset + resolved_limit]








VENDOR_ANALYTICS_PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}
VENDOR_ANALYTICS_DEFAULT_PERIOD = "30d"


def _order_timestamp(order: VendorOrderRead) -> datetime:
    return order.placed_at or order.created_at


def _parse_analytics_period(period: str | None) -> tuple[str, int]:
    normalized = (period or VENDOR_ANALYTICS_DEFAULT_PERIOD).strip().lower()
    if normalized not in VENDOR_ANALYTICS_PERIOD_DAYS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Period must be one of 7d, 30d, or 90d.",
        )
    return normalized, VENDOR_ANALYTICS_PERIOD_DAYS[normalized]


def _build_vendor_daily_points(
    orders: list[VendorOrderRead],
    *,
    period_start: datetime,
    days: int,
) -> list[VendorAnalyticsDailyPoint]:
    buckets: dict[str, dict[str, float]] = {}
    for offset in range(days):
        day = period_start + timedelta(days=offset)
        buckets[day.date().isoformat()] = {"sales": 0.0, "orders": 0}

    for order in orders:
        if order.status not in VENDOR_ANALYTICS_ORDER_STATUSES:
            continue
        timestamp = _order_timestamp(order)
        if timestamp is None or timestamp < period_start:
            continue
        key = timestamp.date().isoformat()
        bucket = buckets.get(key)
        if bucket is None:
            continue
        bucket["sales"] += float(order.total_amount or 0)
        bucket["orders"] += 1

    return [
        VendorAnalyticsDailyPoint(
            date=day,
            sales=round(values["sales"], 2),
            orders=int(values["orders"]),
        )
        for day, values in sorted(buckets.items())
    ]


def fetch_vendor_analytics(
    db: Session,
    user: User,
    *,
    period: str = VENDOR_ANALYTICS_DEFAULT_PERIOD,
) -> VendorAnalyticsRead:
    require_vendor_access(user)
    normalized_period, period_days = _parse_analytics_period(period)

    now = datetime.now(UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=6)
    period_start = today_start - timedelta(days=period_days - 1)

    orders = list_vendor_orders_payloads(db, user)

    today_orders = [
        order
        for order in orders
        if _order_timestamp(order) >= today_start
        and order.status in VENDOR_ANALYTICS_ORDER_STATUSES
    ]
    week_orders = [
        order
        for order in orders
        if _order_timestamp(order) >= week_start
        and order.status in VENDOR_ANALYTICS_ORDER_STATUSES
    ]
    period_orders = [
        order
        for order in orders
        if _order_timestamp(order) >= period_start
        and order.status in VENDOR_ANALYTICS_ORDER_STATUSES
    ]

    open_returns = (
        db.scalar(
            select(func.count(ReturnRequest.id))
            .join(OrderItem, ReturnRequest.order_item_id == OrderItem.id)
            .where(
                OrderItem.vendor_user_id == user.id,
                ReturnRequest.status.in_(VENDOR_OPEN_RETURN_STATUSES),
            )
        )
        or 0
    )

    statement, stage = _join_own_package(
        select(
            OrderItem.product_id,
            OrderItem.title,
            OrderItem.image_url,
            func.sum(OrderItem.quantity).label("units_sold"),
            func.sum(OrderItem.line_total).label("gross_sales"),
        ).join(Order, OrderItem.order_id == Order.id),
        user,
    )
    top_rows = db.execute(
        statement.where(
            OrderItem.vendor_user_id == user.id,
            stage == "delivered",
            func.coalesce(Order.placed_at, Order.created_at) >= period_start,
        )
        .group_by(OrderItem.product_id, OrderItem.title, OrderItem.image_url)
        .order_by(func.sum(OrderItem.line_total).desc())
        .limit(5)
    ).all()

    top_products = [
        VendorTopProductRead(
            product_id=row.product_id,
            product_title=row.title,
            product_image_url=row.image_url,
            units_sold=int(row.units_sold or 0),
            gross_sales=round(float(row.gross_sales or 0), 2),
        )
        for row in top_rows
    ]

    daily_points = _build_vendor_daily_points(
        orders,
        period_start=period_start,
        days=period_days,
    )

    return VendorAnalyticsRead(
        period=normalized_period,
        today_sales=round(sum(order.total_amount for order in today_orders), 2),
        week_sales=round(sum(order.total_amount for order in week_orders), 2),
        today_orders=len(today_orders),
        week_orders=len(week_orders),
        period_sales=round(sum(order.total_amount for order in period_orders), 2),
        period_orders=len(period_orders),
        open_returns=int(open_returns),
        top_products=top_products,
        daily_points=daily_points,
    )








def request_odos_courier(db: Session, user: User, order_id: str) -> dict:
    """Vendor asks ODOS to deliver an order instead of using their own rider.

    Opt-in per order, which is what keeps this from changing the meaning of
    "ready" for every vendor already on the platform. Idempotent: asking twice
    returns the delivery that already exists rather than creating a second one
    (the partial unique index on deliveries would reject it anyway).
    """
    require_vendor_access(user)

    # Off until the courier product can finish a run (D16, BIZ-039): there is
    # no courier onboarding, no pickup or delivery verification and no courier
    # pay, and the vendor is still credited the delivery fee.
    if not settings.courier_dispatch_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="ODOS couriers aren't available yet. Please deliver this order with your own rider.",
        )

    order = db.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.packages))
        .where(Order.id == order_id)
        .with_for_update()
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found."
        )

    # Same ownership test the status endpoint uses: the vendor must actually
    # have items on this order. Checked against the product's owner as well as
    # the denormalized vendor_user_id, because older rows can have the latter
    # unset.
    owns_any = False
    for item in order.items:
        if item.vendor_user_id == user.id:
            owns_any = True
            break
        if db.scalar(
            select(Product.id).where(
                Product.id == item.product_id, Product.vendor_user_id == user.id
            )
        ):
            owns_any = True
            break
    if not owns_any:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )

    ensure_packages(db, order)
    package = package_for_vendor(db, order, user.id)
    if package is not None and package.delivery_status in ("out_for_delivery", "delivered"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order has already left your shop, so there is nothing for a rider to collect.",
        )
    delivery = request_courier_for_order(db, order, actor=user)
    db.commit()
    db.refresh(delivery)
    return {
        "delivery_id": str(delivery.id),
        "status": delivery.status,
        "order_number": order.order_number,
    }


def fetch_vendor_order_tracking(db: Session, user: User, order_id: uuid.UUID) -> dict | None:
    from app.services.delivery_tracking_service import vendor_tracking

    require_vendor_access(user)
    _require_owned_vendor_order(db, user, str(order_id))
    return vendor_tracking(db, user, order_id)


def confirm_vendor_order_return(db: Session, user: User, order_id: uuid.UUID) -> VendorOrderRead:
    """The shop has the package the rider brought back."""
    from app.services.delivery_return_service import confirm_return, vendor_return_delivery

    require_vendor_access(user)
    delivery = vendor_return_delivery(db, user, order_id)
    confirm_return(db, delivery.id, actor=user, actor_type="vendor")
    db.commit()
    return get_vendor_order(db, user, str(order_id))


def _is_ours(event, package) -> bool:
    """Another shop's part of the order is between it and the shopper."""
    about = (event.event_metadata or {}).get("package_id")
    return about is None or package is None or about == str(package.id)


def _package_status_note(order: Order, package, phrase: str) -> str:
    """Timeline copy that names the shop only when there is more than one.

    On the single-vendor orders that are most of the platform, naming the shop
    in every entry would be noise, and the customer's timeline should read
    exactly as it did before packages existed.
    """
    if len(order.packages) <= 1:
        return f"Order {phrase}"
    label = package.store_name or f"Package {package.package_number}"
    return f"{label} · {phrase}"


def update_vendor_order_status(
    db: Session,
    user: User,
    order_id: str,
    payload: VendorOrderStatusUpdate,
) -> VendorOrderRead:
    require_vendor_access(user)
    next_status = payload.status.strip().lower()
    if next_status not in VENDOR_ALLOWED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That vendor status is not supported.",
        )

    order = db.scalar(
        select(Order)
        .options(
            selectinload(Order.items),
            selectinload(Order.user),
            selectinload(Order.timeline),
            selectinload(Order.packages),
        )
        .where(Order.id == order_id)
        .with_for_update()
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found.",
        )

    matching_items = []
    for item in order.items:
        owns_item = item.vendor_user_id == user.id
        if not owns_item:
            owns_item = db.scalar(
                select(Product.id).where(
                    Product.id == item.product_id,
                    Product.vendor_user_id == user.id,
                )
            )
        if owns_item:
            matching_items.append(item)

    if not matching_items:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )

    # Payment gate. Enforced here rather than by hiding a button, because the
    # button is not what moves the order — this endpoint is. Before this guard
    # existed a vendor could confirm, prepare and dispatch an order nobody had
    # paid for, and the dev database contains orders that reached "delivered"
    # with a payment that never settled.
    #
    # Cancelling is exempt: a vendor must always be able to stand down from an
    # order, and refusing that on an unpaid order would strand it.
    if next_status != "cancelled":
        blocked = fulfilment_block_reason(order)
        if blocked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=blocked,
            )

    # This vendor moves *their own package*, never the shared order.
    #
    # The guard below used to compare against `order.vendor_status`, a single
    # column shared by every vendor on the order. On a two-shop order that
    # meant the faster shop marking "ready" pushed the shared status past the
    # slower shop, whose next legitimate step was then rejected with "orders
    # move one stage at a time" — locking a vendor out of items that were
    # sitting on their own shelf. Comparing against the package makes each
    # shop's progress independent, which is what it always should have been.
    ensure_packages(db, order)
    package = package_for_vendor(db, order, user.id)
    if package is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )

    if next_status == "out_for_delivery":
        if order.delivery_method == "collect":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The customer is collecting this order. Type their code when they come for it.",
            )
        if travels_together(order, package):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="One ODOS rider collects this order from every shop on it, so you don't send it yourself.",
            )
    current_status = package.vendor_status
    if next_status == current_status != "out_for_delivery":
        # A second tap. The refund and the stock went back the first time, the
        # customer was told, and a collect code keeps the wrong tries it has had.
        # (A second "out for delivery" sends a returned package again.)
        if payload.ready_in_minutes and next_status in ("confirmed", "processing"):
            package.ready_by = datetime.now(UTC) + timedelta(minutes=payload.ready_in_minutes)
            if package.trip_group is not None:
                offer_when_all_nearly_ready(db, order, package)
        elif next_status == "ready":
            offer_ready_order(db, order, actor=user)
        db.commit()
        already = _serialize_vendor_order(db, user, order)
        if already is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="That order was not found for this vendor.",
            )
        return already
    if next_status != current_status:
        if next_status == "cancelled":
            # A package the rider brought back is on the shelf again.
            if (
                current_status not in VENDOR_STATUS_CANCELLABLE_FROM
                and returned_delivery(db, order, package) is None
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"An order that is already {current_status.replace('_', ' ')} "
                        "can no longer be cancelled here."
                    ),
                )
        else:
            # order_state_service is the authority on what an order may become, and
            # this route used to answer the question itself: a local ladder, and no
            # payment check at all. So an order whose payment was still being
            # confirmed could be packed and dispatched, which is how one reached a
            # customer reading "Checking your payment" above "Out for delivery".
            #
            # The package's own stage is passed because a multi-vendor order is
            # several packages at several stages and the order's single column
            # cannot describe them.
            decision = can_advance_fulfilment(
                order, next_status, current_stage=current_status
            )
            if not decision:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=decision.reason
                    or (
                        f"Orders move one stage at a time — your items on this order "
                        f"are currently {current_status.replace('_', ' ')}."
                    ),
                )

    previous_stage = current_status
    package.vendor_status = next_status
    changed_wallet_vendor_ids: set[uuid.UUID] = set()
    if next_status == "cancelled":
        # A vendor cancelling now withdraws only their own items. It used to be
        # refused outright on any shared cart ("contact ODOS support"), because
        # cancelling wrote straight to the order and would have killed the other
        # vendors' items along with their own.
        package.cancelled_at = datetime.now(UTC)
        package.cancellation_reason = "Cancelled by store"
        package.tracking_eta = None
        # Money and stock. Without this the bag was simply marked cancelled:
        # a vendor could cancel a package somebody had paid for and no refund
        # was ever opened, while the stock stayed decremented. Shared with
        # cancel_vendor_package so both routes cost the same thing.
        settle_cancelled_package(
            db, order, package, initiated_by=user, previous_stage=previous_stage
        )
        record_order_status_event(
            db,
            order,
            status=next_status,
            actor_role="vendor",
            actor_id=user.id,
            note=_package_status_note(order, package, "cancelled by store"),
            event_metadata={"package_id": str(package.id)},
        )
    elif next_status == "out_for_delivery":
        # Not while an ODOS rider holds this shop's package: two people would be
        # carrying one parcel, and the rider stays blocked (BIZ-036, D16).
        # One nobody has taken yet is withdrawn.
        from app.services.delivery_dispatch_service import (
            active_delivery_for_order,
            refuse_while_cancellation_is_open,
            withdraw_unclaimed_delivery,
        )

        refuse_while_cancellation_is_open(order)
        odos_run = active_delivery_for_order(db, order.id, store_id=package.store_id)
        if odos_run is not None:
            withdraw_unclaimed_delivery(db, odos_run)
        # Delivery sub-state (delivery_status, dispatched_at, auto-release
        # scheduling, SMS, the DISPATCHED/REDISPATCHED audit event) is fully
        # owned by delivery_lifecycle_service — this only owns the vendor's
        # own fulfillment-view fields.
        if dispatch_package(db, order, package, actor=user):
            give_shopper_a_code(db, order, package)
    else:
        record_order_status_event(
            db,
            order,
            status=next_status,
            actor_role="vendor",
            actor_id=user.id,
            note=_package_status_note(order, package, next_status.replace("_", " ")),
            event_metadata={"package_id": str(package.id)},
        )
        if payload.ready_in_minutes and next_status != "ready":
            package.ready_by = datetime.now(UTC) + timedelta(minutes=payload.ready_in_minutes)
            if package.trip_group is not None:
                # Perhaps the last of several shops: a rider can set off for that time.
                offer_when_all_nearly_ready(db, order, package)
        if next_status == "ready":
            package_is_packed(db, order, package, actor=user)
        package.tracking_eta = tracking_eta_for_vendor_status(
            next_status,
            order.delivery_method,
            get_delivery_config(db),
        ) or package.tracking_eta

    # Every order-level field the rest of the app reads — vendor_status,
    # delivery_status, progress, settlement_status, the dispatch/delivery
    # timestamps — is derived from the packages here, in one place.
    recompute_order_rollup(order)
    order.tracking_eta = order_tracking_eta(order)

    push_title, push_body = customer_order_status_push_copy(
        order_number=order.order_number,
        vendor_status=next_status,
        tracking_eta=order.tracking_eta,
    )
    status_event = create_notification_event(
        db,
        order.user,
        # Addressed to the shopper, so a shopper kind: "vendor_order_update"
        # was filed as shop business and hidden from their own feed (INT-001).
        kind=ORDER_STATUS_UPDATE_KIND,
        title=push_title,
        body=push_body,
        icon="bag-handle-outline",
        accent="neutral" if next_status != "cancelled" else "warning",
        action_label="Track order",
        route_type="order",
        route_target_id=str(order.id),
        image_key=matching_items[0].image_key if matching_items else None,
    )
    dispatch_customer_order_push(
        user=order.user,
        title=push_title,
        body=push_body,
        order=order,
        notification_event=status_event,
    )
    db.commit()
    db.refresh(order)
    if next_status == "cancelled":
        from app.controllers.order_cancellation_controller import refund_wallet_payments_now

        refund_wallet_payments_now(db, order, user, actor_role="vendor")
        db.refresh(order)
    for vendor_user_id in changed_wallet_vendor_ids:
        publish_vendor_wallet_updates(vendor_user_id)
    realtime_manager.publish_user_event_sync(
        str(order.user_id),
        "order.updated",
        OrderRead.model_validate(order).model_dump(mode="json"),
    )

    vendor_order = _serialize_vendor_order(db, user, order)
    if not vendor_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )

    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.order.updated",
        vendor_order.model_dump(mode="json"),
    )
    dashboard = fetch_vendor_dashboard(db, user)
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.dashboard.updated",
        dashboard.model_dump(mode="json"),
    )
    return vendor_order


def package_is_packed(db: Session, order: Order, package: OrderPackage, *, actor: User) -> None:
    """What follows once a package is ready: the shopper's code, or a rider."""
    package.ready_at = datetime.now(UTC)
    if order.delivery_method == "collect" and order.payment_status in HOLDS_MONEY:
        give_shopper_a_code(db, order, package)
    # No-op unless this vendor asked ODOS to deliver this order. Every
    # order that stays on the vendor's own dispatch flow is unaffected.
    offer_ready_order(db, order, actor=actor, package=package)


def hand_over_vendor_order(db: Session, user: User, order_id: uuid.UUID, code: str) -> VendorOrderRead:
    """The customer read out their code, at the counter or at their door."""
    require_vendor_access(user)
    order = _require_owned_vendor_order(db, user, str(order_id))
    for vendor_user_id in hand_over_with_code(db, user, order.id, code):
        publish_vendor_wallet_updates(vendor_user_id)
    db.refresh(order)
    realtime_manager.publish_user_event_sync(
        str(order.user_id), "order.updated", OrderRead.model_validate(order).model_dump(mode="json")
    )
    return _serialize_vendor_order(db, user, order)


def _require_owned_vendor_order(db: Session, user: User, order_id: str) -> Order:
    require_vendor_access(user)
    order = db.scalar(
        select(Order)
        .options(
            selectinload(Order.items),
            selectinload(Order.user),
            selectinload(Order.timeline),
            selectinload(Order.packages),
        )
        .where(Order.id == order_id)
    )
    if not order or not _matching_vendor_items(db, user, order):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )
    return order


async def set_vendor_order_dispatch_photo(
    db: Session,
    user: User,
    order_id: str,
    photo: UploadFile,
) -> VendorOrderRead:
    order = _require_owned_vendor_order(db, user, order_id)
    # The photo is proof of *this vendor's* handover, so it belongs on their
    # package. On a shared order, a photo of Kofi's dress going out says
    # nothing about Ben's sneakers.
    ensure_packages(db, order)
    package = package_for_vendor(db, order, user.id)
    if package is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )
    if package.vendor_status in {"delivered", "cancelled"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Your items on this order are already {package.vendor_status} — "
                "no need for a dispatch photo now."
            ),
        )

    photo_url = await save_image_upload(photo, folder="orders/dispatch")
    package.dispatch_photo_url = photo_url
    # Mirrored onto the order so the existing admin and customer reads, which
    # know nothing about packages, keep finding a photo where they expect one.
    order.dispatch_photo_url = photo_url
    db.commit()
    db.refresh(order)

    vendor_order = _serialize_vendor_order(db, user, order)
    if not vendor_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )
    realtime_manager.publish_user_event_sync(
        str(user.id),
        "vendor.order.updated",
        vendor_order.model_dump(mode="json"),
    )
    return vendor_order


def notify_vendor_order_departure(
    db: Session,
    user: User,
    order_id: str,
) -> VendorOrderRead:
    order = _require_owned_vendor_order(db, user, order_id)
    ensure_packages(db, order)
    package = package_for_vendor(db, order, user.id)
    if package is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )

    if package.vendor_status not in {"ready", "out_for_delivery"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can only send this heads-up once your items are ready.",
        )
    from app.services.delivery_dispatch_service import active_delivery_for_order

    # Only the shop's own person: "your seller is heading out" is untrue otherwise.
    run = active_delivery_for_order(db, order.id, store_id=package.store_id)
    if order.delivery_method == "collect" or (run is not None and run.fleet == "odos" and run.courier_id is not None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The customer is collecting this order from you."
                if order.delivery_method == "collect"
                else "An ODOS rider has this order, and the customer can see where they are."
            ),
        )
    # Throttled per package: on a three-shop order each shop gets to announce
    # its own departure, but only once.
    if package.departure_notified_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The customer has already been notified you're heading out.",
        )

    package.departure_notified_at = datetime.now(UTC)
    order.departure_notified_at = package.departure_notified_at
    db.commit()
    db.refresh(order)

    preview = order_notification_image(order)
    try:
        departure_event = create_notification_event(
            db,
            order.user,
            kind=ORDER_STATUS_UPDATE_KIND,
            title="The shop is on its way to you",
            body=f"Order #{order.order_number} is on its way from the shop.",
            icon="bicycle-outline",
            accent="info",
            action_label="Track order",
            route_type="order",
            route_target_id=str(order.id),
            image_key=preview["image_key"],
            image_url=preview["image_url"],
        )
        dispatch_customer_order_push(
            user=order.user,
            title="The shop is on its way to you",
            body=f"Order #{order.order_number} is on its way from the shop.",
            order=order,
            notification_event=departure_event,
        )
        db.commit()
    except Exception:
        logger.exception(
            "Failed to send departure notice for order %s",
            order.id,
        )

    vendor_order = _serialize_vendor_order(db, user, order)
    if not vendor_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found for this vendor.",
        )
    return vendor_order














def fetch_vendor_store(db: Session, user: User) -> VendorStoreRead:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )

    return serialize_vendor_store(store)


_SHOP_DAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
_CLOCK_TIME = re.compile(r"([01]?\d|2[0-3]):[0-5]\d")
_PHONE_SHAPE = re.compile(r"\+?[0-9\s().-]+")
_EMAIL_SHAPE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _shop_text(value: str, shortest: int, problem: str) -> str:
    """The text without the spaces around it, which the route's length check counts."""
    cleaned = value.strip()
    if len(cleaned) < shortest:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=problem)
    return cleaned


def _can_be_called(phone: str) -> bool:
    """One number, at home or abroad. A shop may be run from a landline or by someone overseas."""
    return bool(_PHONE_SHAPE.fullmatch(phone)) and 9 <= len(extract_phone_digits(phone)) <= 15


def _hours_are_readable(hours: dict) -> bool:
    for day, entry in hours.items():
        if day not in _SHOP_DAYS or not isinstance(entry, dict):
            return False
        if not entry.get("closed") and not all(
            _CLOCK_TIME.fullmatch(str(entry.get(edge) or "").strip()) for edge in ("open", "close")
        ):
            return False
    return True


def _refuse_unusable_shop_details(
    store: Store,
    *,
    phone: str | None,
    email: str | None,
    latitude: float | None,
    longitude: float | None,
    business_hours: dict | None,
) -> None:
    """Details shoppers or riders could do nothing with. What a shop already has
    is let through, so an old odd value never stops it saving something else."""
    problem = None
    phone, email = (phone or "").strip(), (email or "").strip()
    if phone and phone != store.phone and not _can_be_called(phone):
        problem = "Enter one phone number shoppers can call, such as 024 123 4567."
    elif email and email != store.email and not _EMAIL_SHAPE.fullmatch(email):
        problem = "Enter an email address, like shop@example.com."
    elif (latitude is None) != (longitude is None) or not (
        -90 <= (latitude or 0) <= 90 and -180 <= (longitude or 0) <= 180
    ):
        problem = "That map position isn't on the map. Pin your shop again."
    elif business_hours and business_hours != store.business_hours and not _hours_are_readable(business_hours):
        problem = "Set an opening and a closing time for each day you are open."
    if problem:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=problem)


async def update_vendor_store(
    db: Session,
    user: User,
    *,
    name: str,
    description: str,
    category: str,
    audience_slugs: list[str] | None,
    market_id: str | None,
    location: str | None,
    phone: str | None,
    latitude: float | None,
    longitude: float | None,
    instagram_url: str | None,
    facebook_url: str | None,
    tiktok_url: str | None,
    twitter_url: str | None,
    whatsapp_url: str | None,
    website_url: str | None,
    region: str,
    city: str,
    logo_image: UploadFile | None,
    banner_image: UploadFile | None,
    is_on_vacation: bool | None = None,
    vacation_message: str | None = None,
    business_hours: dict | None = None,
    business_hours_provided: bool = False,
    contact_public: bool | None = None,
    email: str | None = None,
) -> VendorStoreRead:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )
    # The website and the app send every field back on each save. One this shop saved
    # before the check existed must not stop it changing its hours or its logo.
    links = {
        "instagram_url": instagram_url,
        "facebook_url": facebook_url,
        "tiktok_url": tiktok_url,
        "twitter_url": twitter_url,
        "whatsapp_url": whatsapp_url,
        "website_url": website_url,
    }
    _refuse_links_that_run(
        *(link for column, link in links.items() if (link or "").strip() != (getattr(store, column) or ""))
    )
    _refuse_contact_that_acts(
        phone if (phone or "").strip() != (store.phone or "") else None,
        email if (email or "").strip() != (store.email or "") else None,
    )
    _refuse_unusable_shop_details(
        store,
        phone=phone,
        email=email,
        latitude=latitude,
        longitude=longitude,
        business_hours=business_hours if business_hours_provided else None,
    )

    market = get_market(db, market_id)
    store.title = _shop_text(name, 2, "Your shop name needs at least 2 characters.")
    store.slug = build_unique_store_slug(db, store.title, store.id)
    store.description = _shop_text(description, 12, "The description needs at least 12 characters.")
    store.category = _shop_text(category, 2, "Choose your business category.")
    store.audience_slugs = normalize_list(audience_slugs)
    store.market_id = market.id if market else None
    store.market_slug = market.slug if market else None
    store.address = location.strip() if location else None
    store.phone = phone.strip() if phone else None
    if contact_public is not None:
        store.contact_public = contact_public
    if email is not None:
        store.email = email.strip() or None
    # Saved by the vendor through settings, where the stored values are shown:
    # from now on they are the vendor's own and may be published (D19).
    store.contact_confirmed_at = datetime.now(UTC)
    store.latitude = latitude
    store.longitude = longitude
    store.instagram_url = instagram_url.strip() if instagram_url else None
    store.facebook_url = facebook_url.strip() if facebook_url else None
    store.tiktok_url = tiktok_url.strip() if tiktok_url else None
    store.twitter_url = twitter_url.strip() if twitter_url else None
    store.whatsapp_url = whatsapp_url.strip() if whatsapp_url else None
    store.website_url = website_url.strip() if website_url else None
    store.region = _shop_text(region, 2, "Choose your region.")
    # A town saved before this rule must not stop the shop's other settings from saving.
    town = _shop_text(city, 2, "Choose your city or town.")
    if town != store.city:
        store.city = _town(town)
    if is_on_vacation is not None:
        store.is_on_vacation = is_on_vacation
    store.vacation_message = vacation_message.strip() if vacation_message else None
    if business_hours_provided:
        store.business_hours = business_hours

    # The old pictures go only once the new ones are saved: an upload that fails
    # must leave the shop looking as it did.
    replaced = []
    if logo_image:
        replaced.append(store.image_url)
        store.image_url = await save_image_upload(logo_image, folder="stores/logo")
    if banner_image:
        replaced.append(store.image_banner_url)
        store.image_banner_url = await save_image_upload(banner_image, folder="stores/banner")

    db.commit()
    for old_picture in replaced:
        remove_media_file(old_picture)
    db.refresh(store)
    broadcast_catalog_store_change(store)
    return serialize_vendor_store(store)


def list_vendor_applications(
    db: Session,
    user: User,
    *,
    limit: int = 30,
    offset: int = 0,
) -> AdminPageRead[VendorApplicationListItem]:
    require_admin(user)
    statement = (
        select(VendorApplication)
        .options(selectinload(VendorApplication.user))
        .order_by(
            VendorApplication.submitted_at.desc(),
            VendorApplication.created_at.desc(),
        )
    )
    applications, has_more = paginate_scalars(db, statement, limit=limit, offset=offset)
    return AdminPageRead(
        items=[admin_application_item(application) for application in applications],
        has_more=has_more,
    )


def admin_application_item(application: VendorApplication) -> VendorApplicationListItem:
    """The admin's view of one application, applicant name and email included.

    Approve and reject return this too. They used to return the bare
    application, and the admin app replaced its cached record with it, so the
    page header fell back to "Unknown applicant / No email on file" straight
    after a decision (UX-008).
    """
    return VendorApplicationListItem(
        **VendorApplicationRead.model_validate(application).model_dump(),
        full_name=application.user.full_name,
        email=application.user.email,
    )


# stores.description is VARCHAR(255), but VendorApplication holds up to 1000 chars
# in both description fields. Copying either across without truncating raises
# StringDataRightTruncation, which escapes as a bare 500 with no CORS headers --
# the admin UI then reports it as "backend unreachable". 255 is the same limit the
# vendor-facing PATCH /store enforces, so truncating here keeps one invariant.
STORE_DESCRIPTION_MAX_LENGTH = 255


def _store_description_from(application: VendorApplication) -> str:
    source = application.store_description or application.business_description or ""
    return source.strip()[:STORE_DESCRIPTION_MAX_LENGTH]


def _parse_offerings(raw: str | None) -> list[str]:
    """Read the business type off the form.

    Accepts a comma-separated list because the application is submitted as
    multipart, which has no array type. Unknown values are dropped rather than
    rejected, and an empty result becomes products -- the same direction
    `_approved_offerings` fails in, and the one that cannot accidentally hand
    someone an unreviewed service business.
    """
    known = {"products", "services"}
    chosen = {
        part.strip().lower()
        for part in (raw or "").split(",")
        if part.strip().lower() in known
    }
    return sorted(chosen) or ["products"]


LOCATION_MODES = {"provider", "customer", "remote", "agreed"}

#: How many of each list we will store. A form cannot send more (the UI caps
#: it), so anything past this is a client that is not our form.
MAX_SERVICE_CATEGORIES = 5
MAX_SERVICE_AREAS = 20
MAX_QUALIFICATIONS = 10
MAX_PORTFOLIO_IMAGES = 6


def _parse_list_field(raw: str | None, *, limit: int, max_length: int) -> list[str]:
    """Read one of the repeated text fields off the multipart form.

    Separated by newlines rather than commas: service areas and qualifications
    are written by hand and routinely contain commas ("Accra, Greater Accra",
    "Certified electrician, GhIE"). Splitting those on a comma would quietly
    cut one real answer into two wrong ones.
    """
    if not raw:
        return []
    seen: list[str] = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        cleaned = " ".join(line.split())[:max_length]
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
        if len(seen) == limit:
            break
    return seen


def _parse_location_modes(raw: str | None) -> list[str]:
    """Where the work happens. Unknown modes are dropped, like `_parse_offerings`."""
    chosen = {
        part.strip().lower()
        for part in (raw or "").split(",")
        if part.strip().lower() in LOCATION_MODES
    }
    return sorted(chosen)


def _parse_years_experience(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        years = int(raw.strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Years of experience must be a whole number.",
        ) from None
    if years < 0 or years > 70:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Years of experience must be between 0 and 70.",
        )
    return years


def _resolve_service_categories(
    db: Session, raw: str | None, *, required: bool
) -> list[ServiceCategory]:
    """Resolve the chosen trades against the real taxonomy.

    Validated server-side rather than trusted from the form: these slugs decide
    where a provider is listed and which review queue they land in, and an
    application filed under a category that does not exist can never be found.
    """
    slugs = [
        part.strip()
        for part in (raw or "").split(",")
        if part.strip()
    ][:MAX_SERVICE_CATEGORIES]

    if not slugs:
        if required:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Choose at least one service category so customers can find you.",
            )
        return []

    found = list(
        db.scalars(select(ServiceCategory).where(ServiceCategory.slug.in_(slugs))).all()
    )
    missing = sorted(set(slugs) - {category.slug for category in found})
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown service category: {', '.join(missing)}.",
        )
    # Keep the applicant's order -- the first one is their primary trade.
    by_slug = {category.slug: category for category in found}
    return [by_slug[slug] for slug in slugs]


def _approved_offerings(application: VendorApplication) -> list[str]:
    """What an approved application grants the store.

    Falls back to products for anything unrecognised or missing, which is what
    every application submitted before the column existed should mean -- and
    the safe direction to fail, since granting services by accident would put
    an unreviewed provider in front of customers.
    """
    known = {"products", "services"}
    chosen = [value for value in (application.offerings or []) if value in known]
    return chosen or ["products"]


def _apply_provider_profile(store: Store, application: VendorApplication) -> None:
    """Carry the service answers onto the approved store.

    Without this the intake dies in the review queue: the provider would be
    asked for their trade, coverage and credentials once, be approved, and
    then find a blank profile waiting for them.

    Only ever widens. A product shop being approved for services keeps
    whatever it already had, and a re-approval that carries no answer for a
    field leaves the field alone rather than blanking it.
    """
    if "services" not in (store.offerings or []):
        return
    if application.years_experience is not None:
        store.provider_years_experience = application.years_experience
    if application.qualifications:
        store.provider_credentials = application.qualifications
    if application.service_areas:
        store.provider_service_areas = application.service_areas
    if application.service_location_modes:
        store.provider_location_modes = application.service_location_modes
    if application.portfolio_image_urls:
        store.provider_portfolio_urls = application.portfolio_image_urls
    # The trades and the fact that they applied (UX-019). Without these the
    # approved provider was "pending with nothing behind it": not in the
    # provider review queue, and /seller/services asked for the whole
    # application again with the trade they had already picked unselected.
    if application.service_category_ids and not store.provider_category_ids:
        from sqlalchemy.orm import object_session

        from app.models.service import ServiceCategory

        session = object_session(application)
        if session is not None:
            wanted = list(application.service_category_ids)
            ids = session.scalars(
                select(ServiceCategory.id).where(
                    or_(ServiceCategory.slug.in_(wanted), ServiceCategory.id.in_(wanted))
                )
            ).all()
            if ids:
                store.provider_category_ids = sorted(set(ids))
    if store.provider_applied_at is None and store.provider_reviewed_at is None:
        store.provider_applied_at = application.submitted_at or datetime.now(UTC)


def approve_vendor_application(
    db: Session,
    user: User,
    application_id: str,
) -> VendorApplication:
    require_admin(user)
    application = db.scalar(
        select(VendorApplication)
        .options(selectinload(VendorApplication.user))
        .where(VendorApplication.id == application_id)
    )
    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That vendor application was not found.",
        )

    market = get_market(db, application.market_id)
    applicant = application.user
    # A shop going live in a dormant category would sit somewhere no shopper can
    # browse to. Done at approval rather than at submission so a pending or
    # rejected application never lights up an empty aisle.
    #
    # Only for a business that sells products. A services-only application's
    # business_category is its first service trade ("Plumbers"), which lives
    # in service categories; activating it here created an empty
    # "Plumbers" aisle in the shopping catalogue (UX-001).
    if "products" in _approved_offerings(application):
        activated_category = activate_business_category(db, application.business_category)
        if activated_category is not None:
            application.business_category = activated_category.title

    # The certificate follows the application onto the shop, so a document
    # supplied at application time is the same one an admin reads later. Without
    # this the applicant uploaded it, a reviewer saw it, and the approved shop
    # started with nothing on file -- having to ask for it a second time.
    #
    # `submit_certificate` puts the shop in the review queue rather than
    # granting the badge: approving someone to trade is a separate decision from
    # accepting their paperwork, and only the second one earns the badge.
    certificate_key = (application.business_certificate_key or "").strip()
    store = get_vendor_store(db, applicant)
    if not store:
        store = Store(
            id=generate_store_id(),
            slug=build_unique_store_slug(db, application.store_name),
            title=application.store_name,
            category=application.business_category,
            market_id=market.id if market else None,
            market_slug=market.slug if market else None,
            image_key="bag",
            image_url=application.logo_image_url,
            image_banner_key="ladiesstore",
            image_banner_url=application.banner_image_url or application.shop_image_url,
            address=application.store_location,
            latitude=application.store_latitude,
            longitude=application.store_longitude,
            instagram_url=application.store_instagram_url,
            facebook_url=application.store_facebook_url,
            tiktok_url=application.store_tiktok_url,
            twitter_url=application.store_twitter_url,
            # Only the business links the applicant chose to publish. Their
            # login email and personal phone/WhatsApp used to be copied here
            # and went straight onto the public storefront (UX-023, D10). The
            # vendor adds public contact details in store settings; chat is
            # the default contact channel.
            whatsapp_url=application.store_whatsapp_url,
            website_url=application.store_website_url,
            city=application.city,
            region=application.region,
            description=_store_description_from(application),
            rating=0,
            status="active",
            vendor_user_id=applicant.id,
            # What they actually applied to do. Without this the column fell to
            # its `{products}` default, so an approved plumber got a shop and
            # was locked out of every provider endpoint.
            offerings=_approved_offerings(application),
            # A service business has a second review -- of the person, not the
            # listing -- and it starts the moment they are approved to offer
            # services at all.
            provider_verification=(
                "pending" if "services" in _approved_offerings(application) else "unverified"
            ),
        )
        db.add(store)
        _apply_provider_profile(store, application)
    else:
        store.title = application.store_name
        store.slug = build_unique_store_slug(db, store.title, store.id)
        store.category = application.business_category
        # Re-approval is how a product shop becomes a service provider too, so
        # this has to widen an existing store rather than only seed a new one.
        # Union rather than replace: approving a services application must not
        # quietly stop an existing shop from selling the products it already
        # lists.
        granted = _approved_offerings(application)
        store.offerings = sorted({*(store.offerings or []), *granted})
        if "services" in granted and (store.provider_verification or "unverified") == "unverified":
            store.provider_verification = "pending"
        _apply_provider_profile(store, application)
        store.market_id = market.id if market else None
        store.market_slug = market.slug if market else None
        store.image_url = application.logo_image_url or store.image_url
        store.image_banner_url = (
            application.banner_image_url
            or application.shop_image_url
            or store.image_banner_url
        )
        store.address = application.store_location
        store.latitude = application.store_latitude
        store.longitude = application.store_longitude
        store.instagram_url = application.store_instagram_url
        store.facebook_url = application.store_facebook_url
        store.tiktok_url = application.store_tiktok_url
        store.twitter_url = application.store_twitter_url
        # Contact details the vendor set in store settings are theirs to keep;
        # re-approval no longer overwrites them with login details (UX-023).
        store.whatsapp_url = application.store_whatsapp_url or store.whatsapp_url
        store.website_url = application.store_website_url
        store.city = application.city
        store.region = application.region
        store.description = _store_description_from(application)
        store.vendor_user_id = applicant.id
        store.status = "active"

    # Applied here, where the create and update paths have converged, so a
    # re-approval carries it too.
    if certificate_key:
        submit_certificate(store, certificate_key)

    application.status = VendorStatus.APPROVED
    application.reviewed_at = datetime.now(UTC)
    application.rejection_reason = None
    applicant.vendor_status = VendorStatus.APPROVED
    applicant.vendor_rejection_reason = None
    if applicant.role != UserRole.ADMIN:
        applicant.role = UserRole.VENDOR

    create_notification_event(
        db,
        applicant,
        kind="vendor_approved",
        title="Your shop is approved",
        body=f"{application.store_name} is open on ODOS. Add your logo and your first product or service.",
        icon="checkmark-done-outline",
        accent="success",
        action_label="Open dashboard",
        route_type="profile",
        route_target_id=str(applicant.id),
        image_key="bag",
    )
    tell_account_changed(db, applicant.id)
    db.commit()
    db.refresh(application)
    if store:
        db.refresh(store)
        broadcast_catalog_store_change(store)
    _dispatch_vendor_application_approved_email(user=applicant, application=application)
    return application


async def read_application_business_certificate(
    db: Session, user: User, application_id: str
) -> tuple[bytes, str]:
    """An applicant's business certificate, for the admin reviewing them.

    The point of collecting it at application time is that a reviewer can read
    it before deciding. Without this endpoint the document would sit in storage
    until after approval, which is exactly the wrong order.

    Returns bytes rather than a URL: the document is stored privately so that
    seeing it requires passing our own auth, and a URL would undo that the
    moment it was forwarded.
    """
    require_admin(user)
    application = db.scalar(
        select(VendorApplication).where(VendorApplication.id == application_id)
    )
    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That vendor application was not found.",
        )

    key = (application.business_certificate_key or "").strip()
    if not key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This applicant did not supply a business certificate.",
        )

    # The application id, never the key.
    logger.info(
        "Admin %s read the business certificate on application %s",
        user.id,
        application.id,
    )
    return await fetch_private_document(key)


def reject_vendor_application(
    db: Session,
    user: User,
    application_id: str,
    rejection_reason: str | None,
) -> VendorApplication:
    require_admin(user)
    application = db.scalar(
        select(VendorApplication)
        .options(selectinload(VendorApplication.user))
        .where(VendorApplication.id == application_id)
    )
    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That vendor application was not found.",
        )

    reason = rejection_reason or "Please review the store information and apply again."
    application.status = VendorStatus.REJECTED
    application.reviewed_at = datetime.now(UTC)
    application.rejection_reason = reason
    application.user.vendor_status = VendorStatus.REJECTED
    application.user.vendor_rejection_reason = reason
    if application.user.role == UserRole.VENDOR:
        application.user.role = UserRole.CUSTOMER

    create_notification_event(
        db,
        application.user,
        kind="vendor_rejected",
        title="Your shop application needs changes",
        body=reason,
        icon="close-circle-outline",
        accent="warning",
        action_label="Review status",
        route_type="profile",
        route_target_id=str(application.user.id),
        image_key="bag",
    )
    tell_account_changed(db, application.user.id)
    db.commit()
    db.refresh(application)

    # After the commit: the decision is recorded whether or not the mail server
    # is reachable, and a bounced email must not roll back a review an admin has
    # already made. The in-app notification above carries the same reason, so
    # the applicant is told either way.
    if application.user.email:
        try:
            send_vendor_application_rejected_email(
                to_email=application.user.email,
                to_name=application.user.full_name,
                store_name=application.store_name or application.business_name,
                reason=reason,
            )
        except Exception:
            logger.exception(
                "Could not email the rejection for application %s", application.id
            )

    return application


# --------------------------------------------------------------------------
# What this shop charges to deliver
#
# The shop sets the price because the shop pays the rider. A single
# platform-wide fee was a number chosen by the one party not buying the fuel:
# it overcharged the shop delivering two streets away and underpaid the one
# crossing Accra, while ODOS kept the whole fee for a ride it never made.
# --------------------------------------------------------------------------


async def upload_vendor_business_certificate(
    db: Session,
    user: User,
    certificate: UploadFile,
) -> VendorStoreRead:
    """Put the shop in the verification queue with its certificate attached.

    Does not grant the badge -- a vendor who could verify themselves would make
    it worthless. The document goes to private storage and only its key is kept,
    so the certificate is never reachable from a URL.
    """
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )

    key = await save_private_document_upload(certificate, "vendors/certificates")
    submit_certificate(store, key)
    db.commit()
    db.refresh(store)
    # Deliberately not logged with the key: it is the handle to a document
    # carrying a registered business name and number.
    logger.info("Business certificate received for store %s", store.id)
    return serialize_vendor_store(store)


def _delivery_settings_read(store, config, db: Session | None = None) -> VendorDeliverySettingsRead:
    pricing = vendor_delivery_pricing(store, config)
    terms = distance_terms(db) if db is not None else None
    return VendorDeliverySettingsRead(
        economy_fee=store.delivery_fee_economy,
        express_fee=store.delivery_fee_express,
        same_day_fee=store.delivery_fee_same_day,
        free_delivery_threshold=store.free_delivery_threshold,
        express_enabled=bool(store.express_delivery_enabled),
        same_day_enabled=bool(store.same_day_delivery_enabled),
        default_economy_fee=config.economy_fee,
        default_express_fee=config.express_fee,
        default_same_day_fee=config.same_day_fee,
        default_free_delivery_threshold=config.free_shipping_threshold,
        distance_pricing=terms is not None,
        badge=terms.badge(store) if terms else store_delivery_badge(store, config),
        max_fee=MAX_VENDOR_DELIVERY_FEE,
        max_free_delivery_threshold=MAX_FREE_DELIVERY_THRESHOLD,
        is_custom=pricing.is_custom,
        **(delivery_mode_fields(db, store) if db is not None else {}),
    )


def fetch_vendor_delivery_settings(db: Session, user: User) -> VendorDeliverySettingsRead:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )
    return _delivery_settings_read(store, get_delivery_config(db), db)


#: Delivery tiers from slowest to fastest. A shopper paying more must get it sooner.
_DELIVERY_TIERS = (
    ("economy_fee", "delivery_fee_economy", "Economy"),
    ("express_fee", "delivery_fee_express", "Express"),
    ("same_day_fee", "delivery_fee_same_day", "Same-day"),
)


def _reject_inverted_delivery_tiers(provided: dict, store: Store, config, *, by_distance: bool = False) -> None:
    """Refuse rates where a faster delivery costs less than a slower one.

    Priced the wrong way round, the slower tier is not a choice -- it is a worse
    deal in both dimensions, so every shopper picks same-day and the shop has
    quietly promised today's delivery at the economy price. The tiers are only
    meaningful as a ladder.

    The check runs against the *merged* result rather than the payload, because
    a partial save sends one fee and means "leave the rest alone": validating
    the payload alone would wave through a lone express_fee of 5 sitting under
    a stored economy_fee of 19. An effective rate is the value being saved, or
    the shop's stored override, or the platform default -- in that order, which
    is exactly the precedence the shopper will be charged under. When delivery
    is priced by distance an unset rate has no fixed amount to compare, so only
    the prices the shop set itself are held against each other.

    Only fee edits are policed. A shop whose stored rates already violate this
    -- saved before the rule existed -- can still toggle a tier off or change
    its free-delivery threshold; it is only on touching a fee that the result
    has to come out coherent.
    """
    if not any(field in provided for field, _column, _label in _DELIVERY_TIERS):
        return

    effective: list[tuple[str, float]] = []
    for field, column, label in _DELIVERY_TIERS:
        if field in provided and provided[field] is not None:
            value = float(provided[field])
        else:
            stored = None if field in provided else getattr(store, column, None)
            if stored is None and by_distance:
                continue
            value = float(stored) if stored is not None else float(getattr(config, field))
        effective.append((label, value))

    for (slower, slower_fee), (faster, faster_fee) in zip(effective, effective[1:], strict=False):
        if faster_fee < slower_fee:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"{faster} delivery can't cost less than {slower}. "
                    f"You've priced {faster} at GH₵{faster_fee:.2f} and {slower} at "
                    f"GH₵{slower_fee:.2f} — raise {faster} or lower {slower}."
                ),
            )


def update_vendor_delivery_settings(
    db: Session,
    user: User,
    payload: VendorDeliverySettingsUpdate,
) -> VendorDeliverySettingsRead:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )

    # Only fields the client actually sent are touched. Without this, a form
    # that renders three fee inputs and omits the fourth would silently wipe
    # the fourth back to the platform default.
    provided = payload.model_dump(exclude_unset=True)

    for field in ("economy_fee", "express_fee", "same_day_fee"):
        if field in provided and provided[field] is not None and provided[field] > MAX_VENDOR_DELIVERY_FEE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Delivery fees can't be more than GH₵{MAX_VENDOR_DELIVERY_FEE:.0f}. "
                    "If a delivery really costs more than that, talk to ODOS support."
                ),
            )

    if provided.get("free_delivery_threshold") is not None:  # noqa: SIM102 (nested for the comment between the conditions)
        if provided["free_delivery_threshold"] > MAX_FREE_DELIVERY_THRESHOLD:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "A free-delivery threshold above "
                    f"GH₵{MAX_FREE_DELIVERY_THRESHOLD:.0f} isn't an offer anyone can use."
                ),
            )

    _reject_inverted_delivery_tiers(
        provided, store, get_delivery_config(db), by_distance=distance_terms(db) is not None
    )

    # Who delivers. Validated (422 when ODOS can't serve the shop) before any
    # fee is written, so a refused mode change never half-saves the form.
    apply_delivery_mode(
        db,
        store,
        delivery_mode=provided.pop("delivery_mode", None),
        hybrid_fallback_minutes=provided.pop("hybrid_fallback_minutes", None),
    )

    field_map = {
        "economy_fee": "delivery_fee_economy",
        "express_fee": "delivery_fee_express",
        "same_day_fee": "delivery_fee_same_day",
        "free_delivery_threshold": "free_delivery_threshold",
        "express_enabled": "express_delivery_enabled",
        "same_day_enabled": "same_day_delivery_enabled",
    }
    for payload_field, column in field_map.items():
        if payload_field in provided:
            value = provided[payload_field]
            if payload_field in ("express_enabled", "same_day_enabled"):
                # A bool column can't take None; omitting the field leaves it.
                if value is not None:
                    setattr(store, column, bool(value))
            else:
                setattr(store, column, None if value is None else round(float(value), 2))

    db.commit()
    db.refresh(store)

    # Prices only ever apply to future orders. An order already placed keeps
    # the fee it was quoted — recorded on its package at checkout — so a shop
    # raising its price today is never paid the new rate for yesterday's
    # delivery, and never paid less either.
    return _delivery_settings_read(store, get_delivery_config(db), db)


# Re-exported so every module and router importing from here keeps working
# unchanged. The implementations live in app/controllers/vendor/.


# Re-exported so every module and router importing from here keeps working
# unchanged. The implementations live in app/controllers/vendor/.


# Re-exported so every module and router importing from here keeps working
# unchanged. The implementations live in app/controllers/vendor/.


# Re-exported so every module and router importing from here keeps working
# unchanged. The implementations live in app/controllers/vendor/.
from app.controllers.vendor._shared import (  # noqa: E402,F401  (re-exported)
    get_vendor_store,
    require_vendor_access,
)
from app.controllers.vendor.campaigns import (  # noqa: E402,F401  (re-exported)
    _dispatch_admin_voucher_review_alert,
    _get_vendor_voucher,
    _serialize_vendor_voucher,
    _vendor_voucher_stats_map,
    archive_vendor_voucher,
    create_vendor_voucher,
    gift_vendor_voucher,
    list_vendor_voucher_redemptions,
    list_vendor_vouchers,
    update_vendor_voucher,
)
from app.controllers.vendor.returns import (  # noqa: E402,F401  (re-exported)
    _serialize_vendor_return_request,
    get_vendor_return_request,
    list_vendor_return_requests,
    patch_vendor_return_request,
)
from app.controllers.vendor.reviews import (  # noqa: E402,F401  (re-exported)
    _serialize_vendor_review,
    list_vendor_reviews,
    reply_to_vendor_review,
)
