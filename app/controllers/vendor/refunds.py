"""What a vendor can see, and do, about refunds on their orders.

A cancelled paid order creates an OrderRefund. A shopper returning an item creates
a ReturnRequest. They are different tables and only the second had a vendor-facing
view, so a vendor whose customer cancelled saw nothing at all — the money came out
of their settlement and the first they knew of it was the balance.

OrderRefund already carried vendor_user_id. The data was there; nothing exposed it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.controllers.vendor._shared import require_vendor_access
from app.core.config import settings
from app.models import Order, OrderItem, OrderRefund, User
from app.schemas.order import VendorRefundRead


def _hours_remaining(refund: OrderRefund) -> float | None:
    """How long the vendor has left before this escalates. None once settled."""
    if refund.status != "pending":
        return None
    created = refund.created_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if not created:
        return None
    elapsed_hours = (datetime.now(UTC) - created).total_seconds() / 3600
    return round(settings.return_vendor_response_hours - elapsed_hours, 2)


def _serialize(refund: OrderRefund, *, order: Order | None) -> VendorRefundRead:
    return VendorRefundRead(
        id=refund.id,
        reference=refund.reference,
        order_id=refund.order_id,
        order_number=order.order_number if order else "",
        customer_name=(order.user.full_name if order and order.user else None),
        amount=float(refund.amount or 0),
        currency=refund.currency,
        status=refund.status,
        reason_code=refund.reason_code,
        reason_note=refund.reason_note,
        whole_order=refund.vendor_user_id is None,
        created_at=refund.created_at,
        hours_remaining=_hours_remaining(refund),
        settled_at=refund.confirmed_at,
    )


def list_vendor_refunds(db: Session, user: User) -> list[VendorRefundRead]:
    """Every refund touching this vendor, newest first.

    Two kinds qualify. One raised against this vendor's part of a multi-vendor
    order, and one raised against a whole order that contains their items — the
    second has no vendor_user_id at all, so filtering on that column alone would
    hide exactly the case a single-vendor shop sees most.
    """
    require_vendor_access(user)

    their_order_ids = select(OrderItem.order_id).where(OrderItem.vendor_user_id == user.id)

    # Joined rather than lazy-loaded: OrderRefund declares no relationships, and
    # fetching each order separately would be a query per row.
    rows = db.execute(
        select(OrderRefund, Order)
        .join(Order, OrderRefund.order_id == Order.id)
        .options(selectinload(Order.user))
        .where(
            or_(
                OrderRefund.vendor_user_id == user.id,
                (OrderRefund.vendor_user_id.is_(None))
                & (OrderRefund.order_id.in_(their_order_ids)),
            )
        )
        .order_by(OrderRefund.created_at.desc())
    ).all()
    return [_serialize(refund, order=order) for refund, order in rows]


def get_vendor_refund(db: Session, user: User, refund_id: uuid.UUID) -> OrderRefund:
    """One refund, confirmed to belong to this vendor.

    Ownership is re-checked here rather than trusted from the list: an id in a URL
    is a guess until proven otherwise.
    """
    require_vendor_access(user)

    their_order_ids = select(OrderItem.order_id).where(OrderItem.vendor_user_id == user.id)
    return db.scalar(
        select(OrderRefund)
        .where(
            OrderRefund.id == refund_id,
            or_(
                OrderRefund.vendor_user_id == user.id,
                (OrderRefund.vendor_user_id.is_(None))
                & (OrderRefund.order_id.in_(their_order_ids)),
            ),
        )
    )
