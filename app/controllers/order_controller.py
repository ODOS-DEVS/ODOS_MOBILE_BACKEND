import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.controllers.notification_controller import (
    create_notification_event,
    order_notification_image,
)
from app.controllers.vendor_controller import (
    fetch_vendor_dashboard,
    list_vendor_orders_payloads,
)
from app.core.admin_permissions import list_admins_with_feature
from app.core.config import settings
from app.helpers.promo_audit import log_promo_applied, log_promo_rejections
from app.models import (
    CartItem,
    NotificationEvent,
    Order,
    OrderItem,
    Product,
    ReturnRequest,
    Store,
    User,
    VoucherRedemption,
)
from app.schemas.order import (
    OrderCreate,
    OrderItemCreate,
    OrderRead,
    ReturnRequestCreate,
    ReturnRequestRead,
)
from app.services.delivery_lifecycle_service import (
    confirm_delivery_by_customer,
    mark_rescheduled,
    report_delivery_problem,
)
from app.services.delivery_service import (
    get_delivery_config,
    resolve_active_delivery_method,
    resolve_delivery_amount,
    tracking_eta_after_payment,
)
from app.services.distance_pricing import DistanceTerms, distance_terms, plan_trips, quote_by_distance
from app.services.email_service import (
    send_admin_delivery_problem_email,
    send_admin_return_request_email,
)
from app.services.inventory_service import SELLABLE_STORE_STATUSES, available_product_ids
from app.services.money_text import cedis
from app.services.order_package_service import (
    build_packages_for_order,
    ensure_packages,
    group_checkout_items,
)
from app.services.order_timeline_service import record_order_status_event
from app.services.package_pricing_service import (
    build_package_delivery_options,
    packages_shipping_total,
    quote_packages,
)
from app.services.pricing_service import compute_server_subtotal, line_key
from app.services.promotion_engine import calculate_best_discount
from app.services.push_service import (
    build_push_data,
    dispatch_customer_order_push,
    dispatch_customer_return_push,
    send_vendor_order_push,
)
from app.services.realtime_service import realtime_manager
from app.services.sms_service import notify_admins_by_sms, send_order_payment_confirmation_sms

logger = logging.getLogger(__name__)
OPEN_RETURN_REQUEST_STATUSES = {"requested", "under_review", "approved", "awaiting_return", "received"}


def _serialize_order(order: Order) -> dict:
    return OrderRead.model_validate(order).model_dump(mode="json")


def _serialize_return_request(request: ReturnRequest) -> ReturnRequestRead:
    return ReturnRequestRead.model_validate(request)


def _broadcast_order_realtime(db: Session, order: Order) -> None:
    realtime_manager.publish_user_event_sync(
        str(order.user_id),
        "order.updated",
        _serialize_order(order),
    )

    vendor_user_ids = list(
        dict.fromkeys(
            str(vendor_user_id)
            for vendor_user_id in db.scalars(
                select(Product.vendor_user_id).where(
                    Product.id.in_(
                        [item.product_id for item in order.items if item.product_id]
                    ),
                    Product.vendor_user_id.is_not(None),
                )
            ).all()
            if vendor_user_id
        )
    )

    for vendor_user_id in vendor_user_ids:
        vendor_user = db.get(User, vendor_user_id)
        if not vendor_user:
            continue

        vendor_order = next(
            (
                item
                for item in list_vendor_orders_payloads(db, vendor_user)
                if str(item.id) == str(order.id)
            ),
            None,
        )
        if vendor_order:
            realtime_manager.publish_user_event_sync(
                str(vendor_user.id),
                "vendor.order.updated",
                vendor_order.model_dump(mode="json"),
            )

        try:
            dashboard = fetch_vendor_dashboard(db, vendor_user)
        except HTTPException:
            dashboard = None

        if dashboard:
            realtime_manager.publish_user_event_sync(
                str(vendor_user.id),
                "vendor.dashboard.updated",
                dashboard.model_dump(mode="json"),
            )


def _order_vendor_users(db: Session, order: Order) -> list[User]:
    vendor_user_ids = list(
        dict.fromkeys(
            str(vendor_user_id)
            for vendor_user_id in db.scalars(
                select(Product.vendor_user_id).where(
                    Product.id.in_(
                        [item.product_id for item in order.items if item.product_id]
                    ),
                    Product.vendor_user_id.is_not(None),
                )
            ).all()
            if vendor_user_id
        )
    )

    vendors: list[User] = []
    for vendor_user_id in vendor_user_ids:
        vendor_user = db.get(User, vendor_user_id)
        if vendor_user:
            vendors.append(vendor_user)
    return vendors


def _dispatch_vendor_new_order_alerts(db: Session, order: Order) -> None:
    preview = order_notification_image(order)

    for vendor_user in _order_vendor_users(db, order):
        vendor_order = next(
            (
                item
                for item in list_vendor_orders_payloads(db, vendor_user)
                if str(item.id) == str(order.id)
            ),
            None,
        )
        if not vendor_order:
            continue

        item_label = "item" if vendor_order.product_count == 1 else "items"
        amount_label = f"{cedis(vendor_order.total_amount)}"
        notification_body = (
            f"Order #{order.order_number} · {vendor_order.product_count} {item_label} · "
            f"{amount_label}. Tap to fulfil now."
        )

        try:
            vendor_event = create_notification_event(
                db,
                vendor_user,
                kind="vendor_order_received",
                title="New order received",
                body=notification_body,
                icon="receipt-outline",
                accent="warning",
                action_label="View order",
                route_type="vendor_order",
                route_target_id=str(order.id),
                image_key=preview["image_key"],
                image_url=preview["image_url"],
            )
            send_vendor_order_push(
                user=vendor_user,
                title="New order on ODOS",
                body=f"#{order.order_number} · {vendor_order.product_count} {item_label} · {amount_label}",
                data=build_push_data(
                    push_type="vendor_order",
                    route_type="vendor_order",
                    route_target_id=str(order.id),
                    notification_event=vendor_event,
                    extra={
                        "orderId": str(order.id),
                        "orderNumber": order.order_number,
                        "productCount": vendor_order.product_count,
                        "totalAmount": vendor_order.total_amount,
                        "alertKind": "new",
                    },
                ),
            )
        except Exception:
            logger.exception(
                "Failed to send vendor new-order alert for order %s to vendor %s",
                order.id,
                vendor_user.id,
            )


def _generate_order_number(db: Session) -> str:
    for _ in range(10):
        candidate = f"ORD-{secrets.randbelow(900000) + 100000}"
        existing = db.scalar(select(Order.id).where(Order.order_number == candidate))
        if not existing:
            return candidate

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="We couldn't create an order number right now.",
    )


def _dispatch_order_push(
    *,
    user: User,
    title: str,
    body: str,
    order: Order,
    notification_event: NotificationEvent | None = None,
) -> None:
    dispatch_customer_order_push(
        user=user,
        title=title,
        body=body,
        order=order,
        notification_event=notification_event,
    )


def _refuse_own_products(db: Session, user: User, items: list[OrderItemCreate]) -> None:
    """A vendor cannot buy from their own shop (BIZ-013, decision D6).

    Nothing stopped it, and the order that resulted was a "verified purchase"
    the vendor could then review -- buying their own five stars at the price of
    the commission. Services already refuse this (`create_booking`).
    """
    product_ids = [item.product_id for item in items if item.product_id]
    if not product_ids:
        return
    own = db.scalar(
        select(Product.title)
        .where(Product.id.in_(product_ids), Product.vendor_user_id == user.id)
        .limit(1)
    )
    if own is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{own} is from your own shop, so it can't be bought from this account.",
        )


def _validate_checkout_items(db: Session, items: list[OrderItemCreate]) -> None:
    product_ids = [item.product_id for item in items]
    if not product_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your order must include at least one item.",
        )

    products = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_(product_ids))
        ).all()
    }

    # Which of those shops can still take an order. Checkout checked the
    # product and never the shop behind it, so an item whose store had been
    # suspended or closed stayed buyable: it vanished from the catalogue, but
    # anything already in a cart -- or on a page opened before the suspension --
    # went through and was paid for. The shop was in no position to fulfil it.
    #
    # Read from the same set the catalogue filters on, so "sellable" means one
    # thing across the system rather than two that drift.
    #
    # A shop on vacation is still shown, but takes no new orders.
    sellable = {
        store.id: store.is_on_vacation
        for store in db.execute(
            select(Store.id, Store.is_on_vacation).where(
                Store.id.in_({p.store_id for p in products.values() if p.store_id}),
                Store.status.in_(SELLABLE_STORE_STATUSES),
                Store.deleted_at.is_(None),
            )
        ).all()
    }

    for item in items:
        product = products.get(item.product_id)
        if not product:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="One or more items are no longer available.",
            )
        if not product.is_active or product.status != "active":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{product.title or item.title} is no longer available.",
            )
        # Deliberately the same wording as an unavailable product. Whose shop
        # was suspended, and why, is not a shopper's business -- and it is the
        # same outcome for them either way.
        if product.store_id not in sellable:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{product.title or item.title} is no longer available.",
            )
        if sellable[product.store_id]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"The shop selling {product.title or item.title} is on vacation and isn't "
                    "taking orders right now. Remove it to check out."
                ),
            )
        if product.stock < item.quantity:
            remaining = max(product.stock, 0)
            detail = (
                f"Only {remaining} left in stock for {item.title}."
                if remaining
                else f"{item.title} is out of stock."
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail,
            )


def _load_product_snapshot_map(
    db: Session, payload: OrderCreate
) -> dict[str, dict[str, object | None]]:
    return {
        product_id: {
            "is_returnable": bool(is_returnable),
            "vendor_user_id": vendor_user_id,
            "store_id": store_id,
            "image_url": image_url,
            "image_key": image_key,
            "image_urls": image_urls,
            "title": title,
            "category": category,
        }
        for (
            product_id, is_returnable, vendor_user_id, store_id, image_url, image_key, image_urls, title, category,
        ) in db.execute(
            select(
                Product.id,
                Product.is_returnable,
                Product.vendor_user_id,
                Product.store_id,
                Product.image_url,
                Product.image_key,
                Product.image_urls,
                Product.title,
                Product.category,
            ).where(Product.id.in_([item.product_id for item in payload.items]))
        ).all()
    }


def _validate_order_totals(
    payload: OrderCreate,
    *,
    computed_subtotal: float,
    computed_discount: float,
    validated_shipping: float,
) -> float:
    """Recompute the order total from server-derived figures only.

    Every input here is server-side: the subtotal is recomputed from database
    prices, the discount from the promotion engine, and the shipping from a
    delivery quote. The payload is compared against the result, never used to
    produce it.

    This previously used payload.shipping_amount. That was safe only because
    the delivery check raises on a mismatch and happens to run first — a
    correctness guarantee that lived in the ordering of two calls rather than
    in this function, and that nothing would have caught if reordered.

    `validated_shipping` is now the sum of the order's per-package delivery
    fees, each priced by the shop that will carry that package.
    """
    computed_total = round(
        computed_subtotal + validated_shipping - computed_discount, 2
    )
    subtotal_differs = abs(computed_subtotal - payload.subtotal_amount) > 0.01
    discount_differs = abs(computed_discount - payload.discount_amount) > 0.01
    total_differs = abs(computed_total - payload.total_amount) > 0.01

    if subtotal_differs or discount_differs or total_differs:
        # Name the promo code when it is the only thing that disagrees.
        #
        # The usual way this happens is not a broken client: a shopper applies a
        # code, somebody else takes the last use of it, and the discount the
        # server computes is now 0. They were told "The order totals didn't
        # match the selected items", which describes a bug in the app rather
        # than what happened, and suggests nothing they could do about it.
        #
        # Only when the discount is the sole difference. A subtotal or total
        # that is also wrong is a different problem and must not be explained
        # away as a promo code.
        if discount_differs and not subtotal_differs and payload.voucher_code:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"The promo code {payload.voucher_code} is no longer valid for "
                    "this order. Remove it and check the total before paying."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The order totals didn't match the selected items.",
        )
    return computed_total


def _applied_vouchers(db: Session, promo_result) -> list[tuple[object, object]]:
    """(voucher, applied promotion) for every real voucher the engine applied."""
    from app.models import Voucher

    found = []
    seen = set()
    for promo in getattr(promo_result, "applied_promotions", None) or []:
        raw = str(getattr(promo, "voucher_id", "") or "").strip()
        if not raw or raw in seen:
            continue
        try:
            voucher = db.get(Voucher, uuid.UUID(raw))
        except ValueError:
            voucher = None
        if voucher is not None:
            seen.add(raw)
            found.append((voucher, promo))
    return found


def plan_for_flat_order(db: Session, groups, payload: OrderCreate) -> list[int | None]:
    """An app with flat fees still gets its shops collected in one trip."""
    if payload.address_latitude is None or payload.address_longitude is None:
        return [None] * len(groups)
    return plan_trips(
        db, [group.store for group in groups], (payload.address_latitude, payload.address_longitude),
        (distance_terms(db) or DistanceTerms()).reach_km,
    )


def prepare_order_for_checkout(
    db: Session,
    user: User,
    payload: OrderCreate,
    *,
    payment_provider: str = "paystack",
    payment_reference: str | None = None,
) -> Order:
    computed_subtotal = 0.0
    promo_result = None
    _validate_checkout_items(db, payload.items)
    _refuse_own_products(db, user, payload.items)
    product_snapshot_map = _load_product_snapshot_map(db, payload)
    try:
        server_subtotal, resolved_prices = compute_server_subtotal(
            db, payload.items, user_id=user.id
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    for item in payload.items:
        pricing = resolved_prices.get(line_key(item))
        if pricing and abs(pricing.sale_price - item.unit_price) > 0.01:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_why_the_price_differs(db, user, item, pricing),
            )

    # Delivery is priced before the promotion engine runs, not after. The
    # engine needs a shipping figure to apply free-shipping vouchers against,
    # and it used to be handed `payload.shipping_amount` -- a client-supplied
    # number. It now gets the server's own, derived from the cart's packages.
    delivery_config = get_delivery_config(db)
    package_groups = group_checkout_items(db, payload.items, product_snapshot_map)
    distance = None
    terms = distance_terms(db) if payload.delivery_pricing == "distance" else None
    if terms is not None:
        pin = (
            None
            if payload.address_latitude is None or payload.address_longitude is None
            else (payload.address_latitude, payload.address_longitude)
        )
        distance = quote_by_distance(
            db, package_groups, method=payload.delivery_method, pin=pin,
            product_ids=[item.product_id for item in payload.items], terms=terms, config=delivery_config,
        )
        if distance.needs_pin and payload.delivery_method != "collect":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Mark your place on the map first. The delivery price depends on the distance.",
            )
        delivery_options = distance.options
    else:
        delivery_options = build_package_delivery_options(
            groups=package_groups,
            region=payload.address_region,
            city=payload.address_city,
            config=delivery_config,
        )
    requested_option = next(
        (option for option in delivery_options if option.id == payload.delivery_method), None
    )
    if requested_option is not None and not requested_option.available:
        # Say why, rather than quietly pricing another method and then
        # reporting that "the delivery fee changed" (BIZ-025).
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"{requested_option.title} isn't available: "
                f"{requested_option.unavailable_reason or 'choose another delivery option'}."
            ),
        )
    delivery_method = resolve_active_delivery_method(
        delivery_options, payload.delivery_method or "economy"
    )
    validated_shipping = resolve_delivery_amount(delivery_options, delivery_method)
    package_quotes = (
        distance.packages if distance else quote_packages(package_groups, delivery_method, delivery_config)
    )
    if delivery_method == "collect":
        trip_groups = None
    elif distance:
        trip_groups = distance.trip_groups
    else:
        trip_groups = plan_for_flat_order(db, package_groups, payload)

    # Belt and braces: the options total and the per-package sum are computed
    # from the same quotes, so a divergence means a bug in one of them rather
    # than a stale client, and must not be allowed to reach an order.
    if abs(packages_shipping_total(package_quotes) - validated_shipping) > 0.01:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't price delivery for this order. Please try again.",
        )

    if abs(payload.shipping_amount - validated_shipping) > 0.01:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Delivery fee changed. Refresh checkout and choose your "
                "delivery option again."
            ),
        )

    promo_result = calculate_best_discount(
        db,
        user,
        payload.items,
        validated_shipping,
        voucher_code=payload.voucher_code,
        include_auto_apply=True,
    )
    if abs(promo_result.discount_amount - payload.discount_amount) > 0.01:
        # The website and older apps show only the code the shopper typed, not the
        # promotions that apply by themselves. The discount they saw is the one they get.
        shown = calculate_best_discount(
            db,
            user,
            payload.items,
            validated_shipping,
            voucher_code=payload.voucher_code,
            include_auto_apply=False,
        )
        if abs(shown.discount_amount - payload.discount_amount) <= 0.01:
            promo_result = shown
    # Neither note may commit: a wallet checkout holds the shopper's balance locked
    # from before this point until the order is saved, and a commit lets go of it.
    if payload.voucher_code and promo_result.rejected_promotions:
        log_promo_rejections(
            db,
            user=user,
            rejections=promo_result.rejected_promotions,
            voucher_code=payload.voucher_code,
            commit=False,
        )
    if promo_result.applied_promotions:
        log_promo_applied(db, user=user, order=None, result=promo_result, commit=False)

    computed_discount = round(promo_result.discount_amount, 2)
    primary_voucher = promo_result.primary_voucher

    # Every applied voucher holds a use while the order is open, not only the
    # primary: a stacked secondary used to be unlimited (BIZ-024, D11).
    applied_vouchers = _applied_vouchers(db, promo_result)
    if applied_vouchers:
        from app.services.promotion_service import reserve_voucher_usage

        for voucher, _promo in applied_vouchers:
            reserve_voucher_usage(db, user.id, voucher)

    order = Order(
        order_number=_generate_order_number(db),
        user_id=user.id,
        source=payload.source,
        status="pending_payment",
        subtotal_amount=payload.subtotal_amount,
        shipping_amount=validated_shipping,
        delivery_method=delivery_method,
        total_amount=payload.total_amount,
        progress=0.03,
        tracking_eta="Awaiting payment confirmation",
        address_full_name=payload.address_full_name,
        address_phone=payload.address_phone,
        address_street=payload.address_street,
        address_city=payload.address_city,
        address_region=payload.address_region,
        address_landmark=payload.address_landmark,
        address_house_number=payload.address_house_number,
        address_area=payload.address_area,
        address_gps_code=payload.address_gps_code,
        address_latitude=payload.address_latitude,
        address_longitude=payload.address_longitude,
        delivery_instructions=payload.delivery_instructions,
        deliver_on=distance.deliver_on if distance else None,
        payment_type=payload.payment_type,
        payment_label=payload.payment_label,
        payment_status="pending",
        payment_provider=payment_provider,
        payment_reference=payment_reference,
        payment_network=payload.payment_network,
        payment_phone=payload.payment_phone,
        payment_last4=payload.payment_last4,
        voucher_id=primary_voucher.id if primary_voucher else None,
        voucher_code=primary_voucher.code if primary_voucher else None,
        voucher_title=primary_voucher.title if primary_voucher else None,
        discount_amount=computed_discount,
        promotion_breakdown=(
            promo_result.to_breakdown_json()
            if promo_result.applied_promotions
            else None
        ),
    )
    from app.services.delivery_zone_service import dropoff_pin_for_order

    order.address_latitude, order.address_longitude = dropoff_pin_for_order(db, order)

    for item in payload.items:
        product_snapshot = product_snapshot_map.get(item.product_id, {})
        item_pricing = resolved_prices.get(line_key(item))
        # What was sold and for how much is ours to say. The request only picks.
        unit_price = item_pricing.sale_price if item_pricing else item.unit_price
        line_total = round(unit_price * item.quantity, 2)
        computed_subtotal += line_total
        own_images = {product_snapshot.get("image_url"), *(product_snapshot.get("image_urls") or [])}
        image_url = item.image_url if item.image_url in own_images else None
        image_url = image_url or product_snapshot.get("image_url")
        image_key = product_snapshot.get("image_key") or item.image_key
        order.items.append(
            OrderItem(
                product_id=item.product_id,
                title=product_snapshot.get("title") or item.title,
                category=product_snapshot.get("category") or item.category,
                is_flash_sale=bool(item_pricing and item_pricing.is_flash_sale),
                flash_sale_event_id=(
                    item_pricing.flash_event_id
                    if item_pricing and item_pricing.is_flash_sale
                    else None
                ),
                image_url=image_url,
                image_key=image_key,
                quantity=item.quantity,
                unit_price=unit_price,
                line_total=line_total,
                negotiated_agreement_id=getattr(item_pricing, "negotiated_agreement_id", None),
                is_returnable=product_snapshot_map.get(item.product_id, {}).get(
                    "is_returnable",
                    True,
                ),
                vendor_user_id=product_snapshot_map.get(item.product_id, {}).get(
                    "vendor_user_id"
                ),
                store_id=product_snapshot_map.get(item.product_id, {}).get("store_id"),
                selected_color=item.selected_color,
                selected_size=item.selected_size,
            )
        )

    computed_subtotal = round(computed_subtotal, 2)
    if abs(computed_subtotal - server_subtotal) > 0.02:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The order totals didn't match the selected items.",
        )
    computed_total = _validate_order_totals(
        payload,
        computed_subtotal=computed_subtotal,
        computed_discount=computed_discount,
        validated_shipping=round(validated_shipping, 2),
    )
    order.subtotal_amount = computed_subtotal
    order.shipping_amount = round(validated_shipping, 2)
    order.delivery_method = delivery_method
    order.discount_amount = computed_discount
    order.total_amount = computed_total

    db.add(order)
    db.flush()

    # Split every discount over the lines once, in exact pesewas (D11).
    # Settlement, refunds and reversals read these shares from now on.
    from app.models import OrderAppliedVoucher
    from app.services.discount_allocation import allocate_order_discounts

    allocate_order_discounts(db, order)
    for voucher, promo in applied_vouchers:
        db.add(
            OrderAppliedVoucher(
                order_id=order.id,
                voucher_id=voucher.id,
                user_id=user.id,
                voucher_code=(voucher.code or "")[:40],
                discount_amount=round(float(promo.discount_amount or 0), 2),
                funding=promo.funding or "vendor",
            )
        )
    db.flush()

    # One package per vendor, priced by that vendor's own delivery terms. The
    # discount split comes from vendor_allocation_map, which now reads the
    # stored line shares, so the figure a package records and the figure a
    # vendor is eventually paid can never disagree.
    from app.services.finance_math import vendor_allocation_map

    allocations = vendor_allocation_map(order)
    build_packages_for_order(
        db,
        order,
        quotes=package_quotes,
        discount_shares={
            vendor_user_id: allocation["discount_share"]
            for vendor_user_id, allocation in allocations.items()
        },
        trip_groups=trip_groups,
    )
    db.flush()

    # Take the stock, flash units and per-shopper flash allowance now, inside
    # the transaction that creates the order (D1, BIZ-001/004/009). If a line
    # cannot be had this raises 409 naming it and the order is never created --
    # rather than the shopper paying first and the check failing afterwards.
    from app.services.order_reservation_service import reserve_order_inventory

    reserve_order_inventory(db, order)

    # Consume any negotiated agreements this order used. Done after the order
    # exists so the agreement records which order spent it, and inside the same
    # transaction so an order can never be created without its agreement being
    # marked, nor an agreement marked without an order to show for it.
    _consume_negotiated_agreements(db, order, resolved_prices)

    record_order_status_event(
        db,
        order,
        status="pending_payment",
        actor_role="customer",
        note="Order placed, awaiting payment confirmation",
    )
    return order


def _consume_negotiated_agreements(db, order, resolved_prices) -> None:
    """Spend each agreement that priced a line of this order.

    Two checkouts racing for the same agreement both reach this point, but only
    one update matches — the loser is told the agreement is already spent rather
    than both orders quietly getting the discount.
    """
    from app.services.negotiation_service import take_agreement

    spent: set = set()
    for pricing in resolved_prices.values():
        agreement_id = getattr(pricing, "negotiated_agreement_id", None)
        if not agreement_id or agreement_id in spent:
            continue
        spent.add(agreement_id)
        if not take_agreement(db, order, agreement_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "That agreed price has already been used for another order. "
                    "Refresh your cart and try again."
                ),
            )


def _maybe_send_order_payment_confirmation_sms(
    user: User,
    order: Order,
    *,
    wallet_balance_after: float | None = None,
) -> None:
    if not user.phone_verified or not user.phone_number:
        return

    try:
        send_order_payment_confirmation_sms(
            phone_number=user.phone_number,
            order_number=order.order_number,
            subtotal_amount=order.subtotal_amount,
            shipping_amount=order.shipping_amount,
            discount_amount=order.discount_amount,
            total_amount=order.total_amount,
            payment_label=order.payment_label,
            payment_type=order.payment_type,
            wallet_balance_after=wallet_balance_after,
        )
    except Exception:
        logger.exception(
            "Failed to send order payment confirmation SMS for order %s",
            order.id,
        )


def _redeem_order_vouchers(db: Session, user: User, order: Order) -> None:
    """Record a redemption for every voucher on this paid order (D11, BIZ-024).

    Each use was reserved at checkout (reserve_voucher_usage counts open
    orders), and the shopper has now paid the discounted total. Refusing here,
    after the money is taken, is what left captured payments against stuck
    orders (BIZ-004). A voucher disabled or over its limit since checkout is
    logged, not enforced. Before D11 only the primary voucher was redeemed,
    so a stacked secondary's limits never moved.
    """
    from app.models import OrderAppliedVoucher, Voucher
    from app.services.promotion_service import voucher_status as compute_voucher_status

    applied = list(
        db.scalars(select(OrderAppliedVoucher).where(OrderAppliedVoucher.order_id == order.id)).all()
    )
    wanted: list[tuple[uuid.UUID, str, float]] = [
        (row.voucher_id, row.voucher_code, float(row.discount_amount or 0)) for row in applied
    ]
    if not wanted and order.voucher_id:
        wanted = [(order.voucher_id, order.voucher_code or "", float(order.discount_amount or 0))]

    for voucher_id, code, amount in sorted(wanted, key=lambda entry: str(entry[0])):
        already = db.scalar(
            select(VoucherRedemption.id).where(
                VoucherRedemption.order_id == order.id,
                VoucherRedemption.voucher_id == voucher_id,
            )
        )
        if already:
            continue
        # Lock the voucher row to prevent concurrent over-redemption races.
        locked_voucher = db.scalar(select(Voucher).where(Voucher.id == voucher_id).with_for_update())
        if locked_voucher is not None:
            overall_count = int(
                db.scalar(
                    select(func.count(VoucherRedemption.id)).where(
                        VoucherRedemption.voucher_id == locked_voucher.id
                    )
                )
                or 0
            )
            user_count = int(
                db.scalar(
                    select(func.count(VoucherRedemption.id)).where(
                        VoucherRedemption.voucher_id == locked_voucher.id,
                        VoucherRedemption.user_id == user.id,
                    )
                )
                or 0
            )
            current_status = compute_voucher_status(
                locked_voucher, now=datetime.now(UTC), overall_count=overall_count
            )
            over_user_limit = (
                locked_voucher.per_user_limit is not None and user_count >= locked_voucher.per_user_limit
            )
            if current_status in {"expired", "limit_reached", "disabled", "pending_review"} or over_user_limit:
                logger.warning(
                    "Order %s paid with voucher %s now %s (user uses %s); honouring the paid price.",
                    order.order_number, locked_voucher.code, current_status, user_count,
                )
        db.add(
            VoucherRedemption(
                voucher_id=voucher_id,
                user_id=user.id,
                order_id=order.id,
                voucher_code=code or "",
                discount_amount=amount,
            )
        )
        # The next look for an existing redemption has to find this one.
        db.flush()


def activate_order_after_payment(
    db: Session,
    user: User,
    order: Order,
    *,
    wallet_balance_after: float | None = None,
) -> NotificationEvent:
    order.status = "processing"
    order.progress = 0.18
    order.tracking_eta = tracking_eta_after_payment(
        order.delivery_method,
        get_delivery_config(db),
        order.deliver_on,
    )
    order.payment_status = "paid"
    order.paid_at = datetime.now(UTC)
    order.cancelled_at = None
    order.cancellation_reason = None
    record_order_status_event(
        db,
        order,
        status="payment_confirmed",
        actor_role="system",
        note="Payment confirmed — the seller has been notified",
    )

    # Stock was reserved when the order was placed; payment only confirms it.
    # Orders placed before reservations existed still take it here.
    from app.services.order_reservation_service import take_inventory_for_legacy_paid_order

    take_inventory_for_legacy_paid_order(db, order)

    _redeem_order_vouchers(db, user, order)

    if order.source == "cart":
        # Only what this order bought: the payment can land minutes after checkout,
        # with something new in the cart by then.
        bought: dict[str, int] = {}
        for item in order.items:
            bought[item.product_id] = bought.get(item.product_id, 0) + int(item.quantity or 0)
        for cart_item in db.scalars(
            select(CartItem).where(CartItem.user_id == user.id, CartItem.product_id.in_(bought))
        ).all():
            taken = min(cart_item.quantity, bought[cart_item.product_id])
            bought[cart_item.product_id] -= taken
            if taken >= cart_item.quantity:
                db.delete(cart_item)
            else:
                cart_item.quantity -= taken

    from app.controllers.behavior_controller import record_purchase_events_for_order

    record_purchase_events_for_order(db, user, order)

    preview = order_notification_image(order)
    event = create_notification_event(
        db,
        user,
        kind="order_placed",
        title="Order placed",
        body=f"Order #{order.order_number} is paid. We’ll let you know when the seller accepts it.",
        icon="bag-handle-outline",
        accent="neutral",
        action_label="Track order",
        route_type="order",
        route_target_id=str(order.id),
        image_key=preview["image_key"],
        image_url=preview["image_url"],
    )

    _maybe_send_order_payment_confirmation_sms(
        user,
        order,
        wallet_balance_after=wallet_balance_after,
    )
    return event


def _why_the_price_differs(db: Session, user: User, item, pricing) -> str:
    """Say why a cart price is refused when the cause is a negotiated price (A5-R2).

    A shopper paying an agreed price they can't use was told "prices changed,
    refresh your cart", and refreshing changed nothing for them. When an
    agreement at exactly this cart price exists, it names what is wrong with
    it. The generic sentence stays for a real list-price change.
    """
    from app.models.catalog import Product
    from app.models.negotiation import AgreementStatus, NegotiationAgreement

    generic = "Some item prices changed. Refresh your cart and try again."
    try:
        rows = list(db.scalars(
            select(NegotiationAgreement)
            .where(NegotiationAgreement.product_id == item.product_id)
            .order_by(NegotiationAgreement.created_at.desc())
            .limit(20)
        ).all())
    except Exception:
        return generic
    matching = [r for r in rows if abs(float(r.agreed_unit_price or 0) - float(item.unit_price)) <= 0.01]
    if not matching:
        return generic
    product = db.get(Product, item.product_id)
    title = (product.title if product else None) or "this item"
    mine = [r for r in matching if r.customer_user_id == user.id]
    if not mine:
        return (f"The agreed price for {title} isn't available to this account. "
                "Remove it from your cart and add it again at the current price.")
    latest = mine[0]
    if latest.status == AgreementStatus.USED.value:
        return f"The agreed price for {title} has already been used on another order."
    agreed_for = (latest.selected_color or None, latest.selected_size or None)
    if (
        latest.status == AgreementStatus.ACCEPTED.value
        and latest.expires_at > datetime.now(UTC)
        and agreed_for != line_key(item)[1:]
    ):
        words = ", ".join(part for part in agreed_for if part)
        return (f"The agreed price for {title} is only for {words or 'the option you agreed on'}. "
                "Remove this one from your cart and add it again at the current price.")
    if latest.status in (AgreementStatus.EXPIRED.value, AgreementStatus.ACCEPTED.value):
        return f"The agreed price for {title} has expired. Remove it from your cart and add it again."
    return f"The agreed price for {title} is no longer available."


def create_order(db: Session, user: User, payload: OrderCreate) -> Order:
    """Refused. Every ODOS order is paid for before it is fulfilled.

    This endpoint used to accept `payment_type="cash_on_delivery"` — and only
    that — then call `activate_order_after_payment`, which stamps
    `payment_status="paid"`, decrements stock and notifies the vendor to start
    work. ODOS does not offer cash on delivery, so the entire path was a way for
    any signed-in shopper to conjure a fully paid, vendor-released order without
    paying anything.

    Neither the website nor the app ever called it; both create orders through
    `/payments/checkout`, where the order is only activated after the provider's
    own verification. The route stays so that an old client gets a clear refusal
    rather than a 404 it might treat as a network blip.
    """
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Orders must be created through checkout so payment can be verified first.",
    )




def _mark_product_availability(db: Session, orders: list[Order]) -> None:
    """Tell each order line whether its product is still reachable.

    Set on the instance rather than stored, because it is a fact about now and
    not about the order: a product can be delisted and relisted, and an order
    from last month should report whichever is true when somebody opens it.

    One query covers every line across every order passed in.
    """
    items = [item for order in orders for item in order.items]
    if not items:
        return
    live = available_product_ids(db, (item.product_id for item in items))
    for item in items:
        item.product_available = item.product_id in live


def list_orders(db: Session, user: User) -> list[Order]:
    orders = list(
        db.scalars(
            select(Order)
            .options(
                selectinload(Order.items),
                selectinload(Order.return_requests),
                selectinload(Order.timeline),
                selectinload(Order.packages),
            )
            .where(Order.user_id == user.id, Order.hidden_at.is_(None))
            .order_by(Order.placed_at.desc(), Order.created_at.desc())
        ).all()
    )
    _mark_product_availability(db, orders)
    return orders


def get_order(db: Session, user: User, order_id: str) -> Order:
    order = db.scalar(
        select(Order)
        .options(
                selectinload(Order.items),
                selectinload(Order.return_requests),
                selectinload(Order.timeline),
                selectinload(Order.packages),
            )
        .where(Order.id == order_id, Order.user_id == user.id)
    )
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order was not found.",
        )

    _mark_product_availability(db, [order])
    return order


def _part_has_arrived(order: Order, item: OrderItem) -> bool:
    return order.status not in ("cancelled", "expired", "payment_failed") and any(
        package.vendor_user_id == item.vendor_user_id and package.delivery_status == "delivered"
        for package in order.packages
    )


def create_return_request(
    db: Session,
    user: User,
    order_id: str,
    payload: ReturnRequestCreate,
) -> ReturnRequestRead:
    order = get_order(db, user, order_id)

    order_item = next(
        (item for item in order.items if item.id == payload.order_item_id), None
    )
    if not order_item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That order item was not found.",
        )

    # Each shop's part can go back as soon as it is here, whatever the others are doing.
    # A part that was cancelled and refunded never arrived, even once the rest has.
    called_off = any(
        package.vendor_user_id == order_item.vendor_user_id and package.vendor_status == "cancelled"
        for package in order.packages
    )
    if called_off or not (order.status == "delivered" or _part_has_arrived(order, order_item)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can return this once it has been delivered.",
        )

    # Without a deadline a request can arrive a year later, by which point the
    # goods, the vendor's settlement and any evidence are long gone. It runs from
    # the order's last delivery, as the hold on the shop's earnings does (D14), so
    # it hasn't started while another shop's part is still to come. A legacy row
    # with no delivery timestamp counts from when the order was placed.
    window_days = int(settings.return_window_days)
    if window_days > 0 and order.status == "delivered":
        delivered_at = order.delivered_at or order.placed_at or order.created_at
        if delivered_at is not None:
            reference = (
                delivered_at
                if delivered_at.tzinfo
                else delivered_at.replace(tzinfo=UTC)
            )
            if datetime.now(UTC) - reference > timedelta(days=window_days):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Returns close {window_days} days after delivery, and that "
                        "window has passed for this order."
                    ),
                )

    if not order_item.is_returnable:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This product is not eligible for returns or exchanges.",
        )

    if payload.quantity > order_item.quantity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Return quantity cannot be greater than the delivered quantity.",
        )

    # One request at a time for this line, so a double tap can't ask for it twice.
    db.execute(select(OrderItem.id).where(OrderItem.id == order_item.id).with_for_update())

    # A rejected request never consumed any of the item's returnable quantity,
    # but a completed refund/exchange did — without this, a customer could
    # get qty=2 of a qty=3 item refunded, then request qty=3 all over again.
    already_settled_quantity = db.scalar(
        select(func.coalesce(func.sum(ReturnRequest.quantity), 0)).where(
            ReturnRequest.order_item_id == order_item.id,
            ReturnRequest.status.in_(("refunded", "exchanged")),
        )
    ) or 0
    remaining_returnable_quantity = order_item.quantity - already_settled_quantity
    if payload.quantity > remaining_returnable_quantity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "You've already returned or exchanged the maximum quantity for this item."
                if remaining_returnable_quantity <= 0
                else f"You can return at most {remaining_returnable_quantity} more of this item."
            ),
        )

    existing_open_request = db.scalar(
        select(ReturnRequest).where(
            ReturnRequest.order_item_id == order_item.id,
            ReturnRequest.user_id == user.id,
            ReturnRequest.status.in_(OPEN_RETURN_REQUEST_STATUSES),
        )
    )
    if existing_open_request:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="There is already an active return request for this item.",
        )

    refund_amount = None
    if payload.request_type == "refund":
        # What was paid for these units, not their sticker price: a voucher
        # order refunded at unit price paid out more than the shopper spent,
        # straight into a spendable wallet (BIZ-005).
        from app.services.finance_math import line_paid_amount, voucher_store_id_for
        from app.services.return_request_service import units_refunded_before

        refund_amount = line_paid_amount(
            order,
            order_item,
            payload.quantity,
            voucher_store_id=voucher_store_id_for(db, order),
            units_before=units_refunded_before(db, order_item.id),
        )

    return_request = ReturnRequest(
        order_id=order.id,
        order_item_id=order_item.id,
        user_id=user.id,
        request_type=payload.request_type,
        status="requested",
        quantity=payload.quantity,
        reason=payload.reason,
        details=payload.details,
        evidence_image_urls=payload.evidence_image_urls,
        refund_amount=refund_amount,
    )
    db.add(return_request)
    db.commit()

    refreshed_request = db.scalar(
        select(ReturnRequest)
        .options(
            selectinload(ReturnRequest.order).selectinload(Order.items),
            selectinload(ReturnRequest.order).selectinload(Order.return_requests),
        )
        .where(ReturnRequest.id == return_request.id)
    )
    if not refreshed_request:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Your return request was created, but we couldn't reload it.",
        )

    return_event = create_notification_event(
        db,
        user,
        kind="return_requested",
        title="Return request submitted",
        body=f"We've received your {payload.request_type} request for {order_item.title}.",
        icon="refresh-circle-outline",
        accent="warning",
        action_label="View order",
        route_type="order",
        route_target_id=str(order.id),
        image_key=order_item.image_key,
        image_url=order_item.image_url,
    )
    dispatch_customer_return_push(
        user=user,
        title="Return request submitted",
        body=f"We've received your {payload.request_type} request for {order_item.title}.",
        order_id=order.id,
        notification_event=return_event,
    )
    db.commit()
    db.refresh(refreshed_request)
    _notify_vendor_of_return_request(
        db,
        order=order,
        order_item=order_item,
        return_request=refreshed_request,
    )
    _dispatch_admin_return_request_alert(
        db,
        user=user,
        order=order,
        order_item=order_item,
        return_request=refreshed_request,
    )
    _broadcast_order_realtime(db, refreshed_request.order)
    return _serialize_return_request(refreshed_request)


def confirm_order_delivery(db: Session, user: User, order_id: str, package_id=None) -> Order:
    """Thin wrapper: all delivery-completion business logic (state
    validation, settlement, notifications) lives in
    delivery_lifecycle_service so this can't drift from the vendor/admin/
    auto-release completion paths.

    `package_id` confirms one shop's bag. Omitting it confirms everything
    outstanding, which is what "I got my order" means on the single-vendor
    orders that are most of the platform.
    """
    order, _changed_wallet_vendor_ids = confirm_delivery_by_customer(
        db, user, order_id, package_id=package_id
    )
    _broadcast_order_realtime(db, order)
    return order


def _dispatch_admin_delivery_problem_alert(db: Session, *, order: Order, reason: str) -> None:
    admins = list_admins_with_feature(db, "delivery")
    item_label = order.items[0].title if order.items else "this order"
    for admin in admins:
        if not admin.email:
            continue
        try:
            send_admin_delivery_problem_email(
                to_email=admin.email,
                to_name=admin.full_name,
                order_number=order.order_number,
                customer_name=order.address_full_name,
                store_name=item_label,
                reason_label=reason.replace("_", " "),
                details=order.delivery_problem_reason,
                reported_at_label=(order.delivery_problem_reported_at or datetime.now(UTC)).strftime(
                    "%d %b %Y, %I:%M %p UTC"
                ),
                order_id=str(order.id),
                admin_panel_url=settings.admin_panel_url,
            )
        except Exception:
            logger.exception(
                "Failed to send admin delivery-problem alert to %s for order %s", admin.email, order.id
            )

    notify_admins_by_sms(
        db,
        feature="delivery",
        message=(
            f"ODOS: {order.address_full_name} reported a delivery problem on order "
            f"#{order.order_number}. Settlement is on hold until resolved."
        ),
    )


def _notify_vendor_of_return_request(
    db: Session,
    *,
    order: Order,
    order_item: OrderItem,
    return_request: ReturnRequest,
) -> None:
    """Tell the vendor a shopper has opened a return or refund on their item.

    Until this existed the shopper was notified and an admin was alerted, and the vendor —
    the person who packed the item and whose wallet the money comes back out of — was told
    nothing. They found out when their balance moved, or when an admin asked them about it.

    The vendor cannot refuse a refund, so this is not a request for a decision. It is so
    they can arrange collection, contact the shopper, or raise a problem with ODOS before
    the money moves.

    Wrapped like the new-order alert beside it: a failed notification must not undo a
    return the shopper has already successfully opened.
    """
    vendor_user_id = order_item.vendor_user_id
    if not vendor_user_id:
        return

    vendor_user = db.get(User, vendor_user_id)
    if not vendor_user:
        return

    is_refund = return_request.request_type == "refund"
    amount = return_request.refund_amount or (order_item.unit_price * return_request.quantity)
    title = "Refund requested" if is_refund else "Return requested"
    body = (
        f"#{order.order_number} · {order_item.title} · {cedis(float(amount))}"
        if is_refund
        else f"#{order.order_number} · {order_item.title}"
    )

    try:
        vendor_event = create_notification_event(
            db,
            vendor_user,
            kind="vendor_return_requested",
            title=title,
            body=body,
            icon="refresh-circle-outline",
            accent="warning",
            action_label="View order",
            route_type="vendor_order",
            route_target_id=str(order.id),
            image_key=order_item.image_key,
        )
        send_vendor_order_push(
            user=vendor_user,
            title=title,
            body=body,
            data=build_push_data(
                push_type="vendor_order",
                route_type="vendor_order",
                route_target_id=str(order.id),
                notification_event=vendor_event,
                extra={
                    "orderId": str(order.id),
                    "orderNumber": order.order_number,
                    "returnRequestId": str(return_request.id),
                    "requestType": return_request.request_type,
                    "alertKind": "return",
                },
            ),
        )
        db.commit()
    except Exception:
        logger.exception(
            "Failed to alert vendor %s about return request %s",
            vendor_user_id,
            return_request.id,
        )
        db.rollback()


def _dispatch_admin_return_request_alert(
    db: Session,
    *,
    user: User,
    order: Order,
    order_item: OrderItem,
    return_request: ReturnRequest,
) -> None:
    admins = list_admins_with_feature(db, "returns")
    for admin in admins:
        if not admin.email:
            continue
        try:
            send_admin_return_request_email(
                to_email=admin.email,
                to_name=admin.full_name,
                customer_name=user.full_name or user.email,
                order_number=order.order_number,
                item_title=order_item.title,
                request_type=return_request.request_type,
                quantity=return_request.quantity,
                submitted_at_label=datetime.now(UTC).strftime("%d %b %Y, %I:%M %p UTC"),
                return_request_id=str(return_request.id),
                admin_panel_url=settings.admin_panel_url,
            )
        except Exception:
            logger.exception(
                "Failed to send admin return-request alert to %s for order %s",
                admin.email,
                order.id,
            )

    notify_admins_by_sms(
        db,
        feature="returns",
        message=(
            f"ODOS: {user.full_name or user.email} requested a {return_request.request_type} "
            f"for order #{order.order_number} ({order_item.title}). Review in the admin panel."
        ),
    )


def report_order_delivery_problem(
    db: Session,
    user: User,
    order_id: str,
    *,
    reason: str,
    details: str | None,
    package_id=None,
) -> Order:
    order = report_delivery_problem(
        db, user, order_id, reason=reason, details=details, package_id=package_id
    )

    admins = list_admins_with_feature(db, "delivery")
    for admin in admins:
        try:
            create_notification_event(
                db,
                admin,
                kind="delivery_problem_reported",
                title="Customer reported a delivery problem",
                body=f"Order #{order.order_number}: {order.delivery_problem_reason or reason}",
                icon="alert-circle-outline",
                accent="danger",
                action_label="Open Delivery Ops",
                route_type="order",
                route_target_id=str(order.id),
            )
        except Exception:
            logger.exception("Failed to notify admin %s of delivery problem for order %s", admin.id, order.id)
    if admins:
        db.commit()
        db.refresh(order)

    _dispatch_admin_delivery_problem_alert(db, order=order, reason=reason)
    _broadcast_order_realtime(db, order)
    return order


def submit_order_delivery_rating(
    db: Session,
    user: User,
    order_id: str,
    rating: int,
) -> Order:
    order = get_order(db, user, order_id)

    if order.status != "delivered":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can only rate delivery after the order has arrived.",
        )

    order.delivery_rating = rating
    order.delivery_rated_at = datetime.now(UTC)
    from app.services.courier_rating_service import refresh_ratings_for_order

    refresh_ratings_for_order(db, order)
    db.commit()
    db.refresh(order)
    return order


def request_order_reschedule(
    db: Session,
    user: User,
    order_id: str,
    note: str | None,
    package_id=None,
) -> Order:
    order = get_order(db, user, order_id)
    from app.services.delivery_lifecycle_service import _lock_order_by_id
    from app.services.delivery_settlement_service import carried_delivery_for_package

    order = _lock_order_by_id(db, order.id)

    # Checked against the packages rather than the order roll-up: on a
    # multi-shop order, one bag being out for delivery is reason enough to let
    # the customer ask that shop to come back later, even though the order as
    # a whole still reads "processing" because another shop is still packing.
    packages = ensure_packages(db, order)
    if package_id is not None:
        targets = [p for p in packages if str(p.id) == str(package_id)]
        if not targets:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="That package isn't part of this order.",
            )
    else:
        targets = [p for p in packages if p.delivery_status == "out_for_delivery"]

    if not any(p.delivery_status == "out_for_delivery" for p in targets):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reschedule requests are only available while an order is out for delivery.",
        )

    if any(carried_delivery_for_package(db, order, target) for target in targets):
        # The rider is holding it. Putting it back "at the shop" here would stop
        # every clock while it is still out.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your rider already has this package. Call them from your order page to agree a time.",
        )

    # Throttled per package, so asking Kofi to come back later doesn't lock
    # the customer out of telling Ben the same thing.
    for target in targets:
        if not target.reschedule_requested_at:
            continue
        last_requested_at = target.reschedule_requested_at
        if last_requested_at.tzinfo is None:
            last_requested_at = last_requested_at.replace(tzinfo=UTC)
        already_notified_minutes = (
            datetime.now(UTC) - last_requested_at
        ).total_seconds() / 60
        if already_notified_minutes < 10:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You already let the seller know a few minutes ago — no need to send it again.",
            )

    mark_rescheduled(db, order, note=note, package_id=package_id)
    db.commit()
    db.refresh(order)

    preview = order_notification_image(order)
    for vendor_user in _order_vendor_users(db, order):
        try:
            vendor_event = create_notification_event(
                db,
                vendor_user,
                kind="order_reschedule_requested",
                title="Customer isn't home",
                body=(
                    f"Order #{order.order_number}: "
                    f"{note or 'the customer asked to hold or reschedule delivery.'}"
                ),
                icon="time-outline",
                accent="warning",
                action_label="View order",
                route_type="vendor_order",
                route_target_id=str(order.id),
                image_key=preview["image_key"],
                image_url=preview["image_url"],
            )
            send_vendor_order_push(
                user=vendor_user,
                title="Customer isn't home",
                body=(
                    f"Order #{order.order_number} — "
                    f"{note or 'they asked you to hold or reschedule delivery.'}"
                ),
                data=build_push_data(
                    push_type="vendor_order",
                    route_type="vendor_order",
                    route_target_id=str(order.id),
                    notification_event=vendor_event,
                    extra={"orderId": str(order.id), "alertKind": "reschedule"},
                ),
            )
        except Exception:
            logger.exception(
                "Failed to send reschedule alert for order %s to vendor %s",
                order.id,
                vendor_user.id,
            )
    db.commit()
    _broadcast_order_realtime(db, order)
    return order


def delete_order(db: Session, user: User, order_id: str) -> None:
    order = get_order(db, user, order_id)

    if order.status != "cancelled":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only cancelled orders can be removed.",
        )

    # Out of the shopper's list, not out of the records: refunds, the timeline and
    # the proof of what a rider did hang off this row.
    order.hidden_at = order.hidden_at or datetime.now(UTC)
    db.commit()
