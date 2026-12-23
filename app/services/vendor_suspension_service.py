"""What happens to a suspended vendor's open orders (BIZ-020, decision D2).

Suspension used to flip the vendor and store status and nothing else. The
vendor was then locked out of fulfilment (403 on every order action), so any
paid order they held sat at `processing` indefinitely: the shopper was never
told, no admin was asked to decide, and money stayed captured for goods no one
could ship.

Now, on suspension:
  * every shopper with an open package from that vendor is told the seller is
    paused and that ODOS will either complete or cancel-and-refund it;
  * admins who handle orders are alerted with the list;
  * the suspending admin sees the open orders in the response.

The vendor stays locked out. An admin settles the orders through
`cancel_open_orders_for_vendor`, which cancels each package through the same
`cancel_vendor_package` path every other cancel uses (refund, stock, vendor
notice) -- not by writing statuses directly.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Order, User
from app.models.order import OrderPackage
from app.services import order_state_service as st

logger = logging.getLogger(__name__)

#: A package in one of these is finished for the vendor: nothing to strand.
_CLOSED_PACKAGE_STAGES = frozenset({"cancelled", "delivered"})
_CLOSED_ORDER_STATUSES = ("cancelled", "refunded", "completed", "expired", "payment_failed")


@dataclass
class OpenVendorOrder:
    order_id: uuid.UUID
    order_number: str
    shopper_id: uuid.UUID
    package_stage: str

    @property
    def cancellable(self) -> bool:
        return self.package_stage not in st.AFTER_DISPATCH


@dataclass
class SuspendedOrdersOutcome:
    cancelled: list[str] = field(default_factory=list)
    refunds_opened: int = 0
    left_in_transit: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def open_orders_for_vendor(db: Session, vendor_id) -> list[OpenVendorOrder]:
    """Paid orders where this vendor's package is not yet delivered or cancelled."""
    rows = db.execute(
        select(Order.id, Order.order_number, Order.user_id, OrderPackage.vendor_status)
        .join(OrderPackage, OrderPackage.order_id == Order.id)
        .where(
            OrderPackage.vendor_user_id == vendor_id,
            OrderPackage.vendor_status.notin_(_CLOSED_PACKAGE_STAGES),
            Order.payment_status == "paid",
            Order.status.notin_(_CLOSED_ORDER_STATUSES),
        )
        .order_by(Order.created_at)
    ).all()
    return [
        OpenVendorOrder(
            order_id=row[0],
            order_number=row[1],
            shopper_id=row[2],
            package_stage=(row[3] or "pending").strip().lower(),
        )
        for row in rows
    ]


def notify_suspension_consequences(db: Session, vendor: User, store_name: str) -> list[OpenVendorOrder]:
    """Tell shoppers and order admins. Never raises: suspension must not fail on a notice."""
    from app.controllers.notification_controller import create_notification_event

    try:
        open_orders = open_orders_for_vendor(db, vendor.id)
    except Exception:
        logger.exception("Could not list open orders for suspended vendor %s", vendor.id)
        return []
    if not open_orders:
        return []

    for entry in open_orders:
        shopper = db.get(User, entry.shopper_id)
        if shopper is None:
            continue
        try:
            create_notification_event(
                db,
                shopper,
                kind="order_seller_paused",
                title="A seller on your order is paused",
                body=(
                    f"{store_name} can't fulfil order #{entry.order_number} right now. "
                    "ODOS will either complete it or cancel it and refund you in full — "
                    "you can also cancel it yourself for a full refund."
                ),
                icon="pause-circle-outline",
                accent="warning",
                route_type="order",
                route_target_id=str(entry.order_id),
            )
        except Exception:
            logger.exception("Could not notify shopper about suspended vendor on %s", entry.order_number)
    db.commit()

    _alert_order_admins(db, vendor=vendor, store_name=store_name, open_orders=open_orders)
    return open_orders


def _alert_order_admins(db: Session, *, vendor: User, store_name: str, open_orders: list[OpenVendorOrder]) -> None:
    from app.core.admin_permissions import list_admins_with_feature
    from app.core.config import settings
    from app.services.email_service import send_admin_suspended_vendor_orders_email
    from app.services.sms_service import notify_admins_by_sms

    numbers = [entry.order_number for entry in open_orders]
    for admin in list_admins_with_feature(db, "orders"):
        if not admin.email:
            continue
        try:
            send_admin_suspended_vendor_orders_email(
                to_email=admin.email,
                to_name=admin.full_name,
                store_name=store_name,
                open_orders=len(open_orders),
                order_numbers=numbers,
                vendor_id=str(vendor.id),
                admin_panel_url=settings.admin_panel_url,
            )
        except Exception:
            logger.exception("Failed to alert %s about suspended vendor %s", admin.email, vendor.id)
    try:
        notify_admins_by_sms(
            db,
            feature="orders",
            message=(
                f"ODOS: {store_name} was suspended with {len(open_orders)} open paid "
                "order(s). Review them in the admin panel."
            ),
        )
    except Exception:
        logger.exception("Failed to SMS admins about suspended vendor %s", vendor.id)


def cancel_open_orders_for_vendor(
    db: Session, admin: User, vendor_id, *, note: str | None = None
) -> SuspendedOrdersOutcome:
    """Cancel and refund every package of this vendor that has not left the shelf.

    Packages already out for delivery are left alone and reported: the goods
    are with a courier, and pulling the order now would refund a parcel that
    may still arrive.
    """
    from fastapi import HTTPException

    from app.controllers.order_cancellation_controller import cancel_vendor_package

    outcome = SuspendedOrdersOutcome()
    for entry in open_orders_for_vendor(db, vendor_id):
        if not entry.cancellable:
            outcome.left_in_transit.append(entry.order_number)
            continue
        try:
            refund = cancel_vendor_package(
                db,
                admin,
                str(entry.order_id),
                vendor_id,
                reason_code="vendor_issue",
                note=note or "Seller suspended — cancelled by ODOS support",
                actor_role="admin",
            )
        except HTTPException as exc:
            db.rollback()
            logger.warning("Could not cancel %s for suspended vendor: %s", entry.order_number, exc.detail)
            outcome.failed.append(entry.order_number)
            continue
        outcome.cancelled.append(entry.order_number)
        if refund is not None:
            outcome.refunds_opened += 1
    return outcome
