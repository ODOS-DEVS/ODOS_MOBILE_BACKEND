"""A rider's rating, from the delivery ratings shoppers leave on orders.

A shopper rates an order's delivery once, 1 to 5, and may change it. A rider's
rating is the plain average over the orders they delivered, each order counting
once. Always recomputed from the orders, so changing a rating replaces it.

An order can hold several shops' packages, and its one rating can't be split
between the people who brought them. It counts only when this rider brought
every package that wasn't cancelled; a mixed order rates nobody.
"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import Courier, Delivery, DeliveryStatus, Order, OrderPackage

_DELIVERED = DeliveryStatus.DELIVERED.value


def refresh_ratings_for_order(db: Session, order: Order) -> None:
    """Recompute every rider who delivered part of this order. The caller
    commits. Riders are locked in id order, so two shoppers rating the same
    rider at once can't lose one of the two."""
    db.flush()
    riders = db.scalars(
        select(Courier)
        .where(
            Courier.id.in_(
                select(Delivery.courier_id).where(
                    Delivery.order_id == order.id, Delivery.status == _DELIVERED
                )
            )
        )
        .order_by(Courier.id)
        .with_for_update()
    ).all()
    for rider in riders:
        rider.rating = average_rating(db, rider.id)


def average_rating(db: Session, courier_id) -> float | None:
    def brought(*extra):
        return (
            select(Delivery.id)
            .where(
                Delivery.order_id == Order.id,
                Delivery.courier_id == courier_id,
                Delivery.status == _DELIVERED,
                *extra,
            )
            .correlate(Order, OrderPackage)
            .exists()
        )

    live = (OrderPackage.order_id == Order.id, OrderPackage.vendor_status != "cancelled")
    live_count = select(func.count(OrderPackage.id)).where(*live).correlate(Order).scalar_subquery()
    brought_by_others = (
        select(OrderPackage.id)
        .where(*live, ~brought(Delivery.vendor_id == OrderPackage.store_id))
        .correlate(Order)
        .exists()
    )
    average = db.scalar(
        select(func.avg(Order.delivery_rating)).where(
            Order.delivery_rating.is_not(None),
            brought(),
            or_(live_count <= 1, ~brought_by_others),
        )
    )
    return round(float(average), 2) if average is not None else None
