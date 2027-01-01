"""Take stock when an order is placed; give back exactly that, once.

Decision D1 (docs/qa/architecture/decisions-round1.md). Before this, an order
took nothing at checkout: stock and flash-sale allocations were checked per
line and then decremented only after the gateway had taken the money
(`activate_order_after_payment`). That produced four bug classes at once:

  * BIZ-001 -- cancelling or expiring an *unpaid* order "restocked" units that
    were never taken, so stock grew with every abandoned checkout;
  * BIZ-004 -- two shoppers could both pay for the last unit (or the last flash
    unit); the second was charged and then hit a 409 inside the payment
    callback, leaving a captured payment against a stuck order;
  * BIZ-009 -- the vendor's per-shopper flash limit was never read;
  * and two lines of the same product were each checked against full stock.

The model now:

  * `reserve_order_inventory` runs inside the order-creation transaction. It
    locks the product (and flash allocation) rows in a fixed order, checks
    the *aggregated* quantity per product, takes the stock, counts the flash
    units, enforces `max_per_user`, and marks the order `reserved`. If any
    line cannot be had, it raises 409 naming that line and the caller's
    transaction rolls back -- no order exists.
  * `release_order_inventory` gives back exactly what was taken, guarded by
    `inventory_state` so a second call (two sweeps, a cancel racing an
    expiry) is a no-op.
  * Payment activation no longer touches stock for a reserved order.

Orders placed before the migration have `inventory_state = NULL`. Their stock
was taken only if they were paid, so release returns stock for those only
when paid -- which is the BIZ-001 fix for the legacy rows -- and activation
still takes it for them, as it always did.
"""

from __future__ import annotations

import uuid
from collections import defaultdict

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Order, OrderItem, Product

RESERVED = "reserved"
RELEASED = "released"

#: Order statuses whose flash units still count against a shopper's
#: `max_per_user` -- everything except orders that never went anywhere.
_NOT_HOLDING = ("cancelled", "expired", "payment_failed")


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _aggregate(order: Order) -> tuple[dict[str, int], dict[str, str]]:
    quantities: dict[str, int] = defaultdict(int)
    titles: dict[str, str] = {}
    for item in order.items:
        if not item.product_id:
            continue
        quantities[item.product_id] += int(item.quantity or 0)
        titles.setdefault(item.product_id, item.title)
    return dict(quantities), titles


def _flash_quantities(items) -> dict[tuple, int]:
    totals: dict[tuple, int] = defaultdict(int)
    for item in items:
        if item.product_id and item.is_flash_sale and item.flash_sale_event_id:
            # Pricing hands the event id over as a string; the allocation row
            # holds a UUID. Normalise, or the lookup silently matches nothing
            # and the flash limits are skipped (as they were in the first cut).
            event_id = item.flash_sale_event_id
            if not isinstance(event_id, uuid.UUID):
                event_id = uuid.UUID(str(event_id))
            totals[(event_id, item.product_id)] += int(item.quantity or 0)
    return dict(totals)


def _take_stock(db: Session, order: Order, *, reason: str, note: str) -> None:
    """Lock, check the aggregated quantities, decrement, ledger, and count flash units."""
    from app.controllers.vendor_controller import broadcast_catalog_product_change
    from app.models import FlashSaleEventProduct
    from app.services.inventory_service import record_stock_change

    quantities, titles = _aggregate(order)
    if not quantities:
        return

    # Sorted, so two checkouts for overlapping baskets lock in the same order
    # and cannot deadlock each other.
    product_ids = sorted(quantities)
    products = {
        product.id: product
        for product in db.scalars(
            select(Product)
            .where(Product.id.in_(product_ids))
            .order_by(Product.id)
            .with_for_update()
            # Without this the lock is taken but the stock is read from
            # whatever instance the session already holds -- a value from
            # before the other checkout committed. The lock would then
            # protect nothing.
            .execution_options(populate_existing=True)
        ).all()
    }

    for product_id in product_ids:
        product = products.get(product_id)
        title = titles.get(product_id) or "An item"
        if product is None:
            raise _conflict(f"{title} is no longer available.")
        wanted = quantities[product_id]
        on_hand = max(int(product.stock or 0), 0)
        if on_hand < wanted:
            raise _conflict(
                f"Only {on_hand} left in stock for {title}." if on_hand else f"{title} is out of stock."
            )

    flash = _flash_quantities(order.items)
    if flash:
        allocations = {
            (row.event_id, row.product_id): row
            for row in db.scalars(
                select(FlashSaleEventProduct)
                .where(
                    FlashSaleEventProduct.event_id.in_({key[0] for key in flash}),
                    FlashSaleEventProduct.product_id.in_({key[1] for key in flash}),
                )
                .order_by(FlashSaleEventProduct.event_id, FlashSaleEventProduct.product_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).all()
        }
        for key, wanted in sorted(flash.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
            allocation = allocations.get(key)
            if allocation is None:
                continue
            title = titles.get(key[1]) or "This item"
            if allocation.stock_limit is not None and allocation.units_sold + wanted > allocation.stock_limit:
                units_left = max(allocation.stock_limit - allocation.units_sold, 0)
                raise _conflict(
                    f"Only {units_left} left at the flash sale price for {title}."
                    if units_left
                    else f"The flash sale price for {title} has sold out."
                )
            if allocation.max_per_user is not None:
                already = int(
                    db.scalar(
                        select(func.coalesce(func.sum(OrderItem.quantity), 0))
                        .join(Order, Order.id == OrderItem.order_id)
                        .where(
                            Order.user_id == order.user_id,
                            Order.id != order.id,
                            Order.status.notin_(_NOT_HOLDING),
                            OrderItem.is_flash_sale.is_(True),
                            OrderItem.flash_sale_event_id == key[0],
                            OrderItem.product_id == key[1],
                        )
                    )
                    or 0
                )
                if already + wanted > allocation.max_per_user:
                    left = max(allocation.max_per_user - already, 0)
                    raise _conflict(
                        f"The flash sale price for {title} is limited to "
                        f"{allocation.max_per_user} per customer"
                        + (f"; you can add {left} more." if left else "; you have reached it.")
                    )
            allocation.units_sold += wanted

    for product_id in product_ids:
        product = products[product_id]
        changed = record_stock_change(
            db,
            product,
            new_stock=int(product.stock or 0) - quantities[product_id],
            reason=reason,
            reference_type="order",
            reference_id=str(order.id),
            note=note,
        )
        if changed:
            broadcast_catalog_product_change(product)


def _already_returned_vendor_ids(order: Order) -> set:
    """Vendors whose package was cancelled on its own.

    `settle_cancelled_package` restocks that package's lines when it is
    cancelled, so a later whole-order release must not give them back again.
    """
    return {
        package.vendor_user_id
        for package in (getattr(order, "packages", None) or [])
        if (package.vendor_status or "").strip().lower() == "cancelled"
        and package.vendor_user_id is not None
    }


def _give_back(db: Session, order: Order, *, note: str) -> None:
    skip_vendors = _already_returned_vendor_ids(order)
    items = [item for item in order.items if item.vendor_user_id not in skip_vendors]
    _give_back_items(db, order, items, reason="order_release", note=note)


def give_back_package(db: Session, order: Order, vendor_user_id) -> None:
    """One shop's part was cancelled on its own: its stock and flash units go back."""
    items = [item for item in order.items if vendor_user_id is None or item.vendor_user_id == vendor_user_id]
    _give_back_items(
        db, order, items, reason="return_restock", note=f"Package cancelled on order #{order.order_number}"
    )


def _give_back_items(db: Session, order: Order, items, *, reason: str, note: str) -> None:
    from app.controllers.vendor_controller import broadcast_catalog_product_change
    from app.models import FlashSaleEventProduct
    from app.services.inventory_service import record_stock_change

    quantities: dict[str, int] = defaultdict(int)
    for item in items:
        if item.product_id:
            quantities[item.product_id] += int(item.quantity or 0)
    for product_id in sorted(quantities):
        product = db.scalar(
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if product is None:
            continue
        changed = record_stock_change(
            db,
            product,
            new_stock=int(product.stock or 0) + quantities[product_id],
            reason=reason,
            reference_type="order",
            reference_id=str(order.id),
            note=note,
        )
        # A listing the abandoned checkout sold out is back on sale by now:
        # record_stock_change relists it. Suspended, pending and hidden
        # products are left exactly as they are.
        if changed:
            broadcast_catalog_product_change(product)

    for (event_id, product_id), qty in _flash_quantities(items).items():
        allocation = db.scalar(
            select(FlashSaleEventProduct)
            .where(
                FlashSaleEventProduct.event_id == event_id,
                FlashSaleEventProduct.product_id == product_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if allocation is not None:
            allocation.units_sold = max(int(allocation.units_sold or 0) - qty, 0)


def reserve_order_inventory(db: Session, order: Order) -> None:
    """Take this order's stock and flash units now, or raise 409 and take nothing.

    Call inside the transaction that creates the order, after its items exist.
    """
    if order.inventory_state == RESERVED:
        return
    _take_stock(
        db,
        order,
        reason="order_reserve",
        note=f"Reserved for order #{order.order_number}",
    )
    order.inventory_state = RESERVED
    db.flush()


def take_inventory_for_legacy_paid_order(db: Session, order: Order) -> None:
    """Activation path for an order placed before reservations existed.

    Such an order took nothing at checkout, so payment takes it now -- the old
    behaviour, kept only for those rows. Afterwards it is `reserved` like any
    other, so release is exact from here on.
    """
    if order.inventory_state is not None:
        return
    _take_stock(
        db,
        order,
        reason="order_sale",
        note=f"Sold on order #{order.order_number}",
    )
    order.inventory_state = RESERVED


def order_holds_inventory(order: Order) -> bool:
    if order.inventory_state == RESERVED:
        return True
    if order.inventory_state is None:
        # Legacy: stock was taken when (and only when) it was paid.
        return (order.payment_status or "").lower() == "paid"
    return False


def release_order_inventory(db: Session, order: Order, *, note: str, back_at_shop: bool = False) -> bool:
    """Give back what this order holds, exactly once. Returns whether anything moved.

    Callers hold the order row lock (cancellation `_load`, the expiry sweep's
    conditional update), and the state flips in the same transaction, so a
    second caller finds `released` and does nothing.
    """
    from app.services import order_state_service as st

    if not order_holds_inventory(order):
        if order.inventory_state is None:
            order.inventory_state = RELEASED
        return False
    if st.vendor_stage(order) in st.AFTER_DISPATCH and not back_at_shop:
        # Goods have left the shelf; they come back through a return, not here.
        return False
    _give_back(db, order, note=note)
    order.inventory_state = RELEASED
    db.flush()
    return True
