"""Stock visibility, vendor inventory alerts, and stock movement ledger.

Customer catalog only shows active products with stock > 0.
When stock hits 0, products are auto-marked out_of_stock and hidden. Restocking
puts them back on sale: only selling out took them down.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.controllers.notification_controller import create_notification_event
from app.models import InventoryMovement, Order, OrderItem, Product, Store, User
from app.models.inventory import INVENTORY_MOVEMENT_REASONS
from app.services.push_service import build_push_data, send_expo_push_notification

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

LOW_STOCK_THRESHOLD = 2
OUT_OF_STOCK_STATUS = "out_of_stock"

# Order statuses that still hold inventory for fulfillment.
OPEN_ORDER_STATUSES = {
    "pending",
    "confirmed",
    "processing",
    "ready",
    "out_for_delivery",
}


#: A shop a shopper may buy from. "suspended" and "deleted" are the other two,
#: and both mean the same thing here: nothing of theirs is for sale.
SELLABLE_STORE_STATUSES = ("active",)

#: The shop ODOS talks to people through, not one anybody can buy from.
#:
#: Support chat needs a store row to hang a thread on, so opening the first
#: support conversation creates one -- active, and at sort_order 0, which put it
#: first in the shopper's store list. It has no products, so tapping it led to
#: an empty shelf with ODOS's own name on it.
PLATFORM_STORE_SLUG = "odos-official"


def customer_visible_product_filters():
    """SQLAlchemy filters for shopper-facing catalog surfaces.

    The shop has to be open, not just the product listed. Suspending a store used
    to change stores.status and nothing else: its products stayed listed,
    searchable and buyable, so a suspended vendor went on taking orders and money.

    A product with no store is excluded by the same clause, deliberately. Nobody
    is answerable for fulfilling it, and 36 such rows exist — invisible to their
    vendor because they carry no owner either.

    Vacation mode is left alone. That is a shop saying "back soon" and the
    storefront already labels it; suspension is ODOS saying "not while we look
    into this".
    """
    return and_(
        Product.is_active.is_(True),
        Product.status == "active",
        Product.stock > 0,
        Product.store_id.in_(
            select(Store.id).where(Store.status.in_(SELLABLE_STORE_STATUSES))
        ),
        ~_priced_below_its_category_floor(),
    )


def _priced_below_its_category_floor():
    """True for a product cheaper than its category allows.

    Placeholder listings at GH₵1 were reaching shoppers, dragging store cards
    down to "From GH₵1" and producing -99% badges on products nobody ever
    finished pricing. Hiding them is the only honest option: the price is not a
    deal, it is an unfinished form.

    Put here rather than in each surface because this is the one place that
    decides what a shopper may see. Adding it anywhere else would start the
    same drift ODOS-01 just finished undoing.

    A category with no floor set excludes nothing, which is every category until
    somebody chooses a number. `EXISTS` rather than a join so a product in
    several categories is hidden if *any* of them says it is too cheap -- the
    strictest floor wins, because the alternative is a furniture listing
    sneaking in under the groceries floor.
    """
    from app.models.catalog import Category

    return (
        select(Category.id)
        .where(
            Category.min_price.isnot(None),
            Category.slug == func.any(Product.category_slugs),
            Product.price < Category.min_price,
        )
        .exists()
    )


def mark_product_out_of_stock(product: Product) -> bool:
    """Hide a zero-stock product from the shopper app. Returns True if changed."""
    if product.stock > 0:
        return False
    # Preserve admin suspension, pending review and a deliberate hide. A hidden
    # product relabelled "out_of_stock" would come back on sale at the next
    # restock, undoing what the seller or a moderator decided.
    if product.status in {"suspended", "pending", "hidden"}:
        return False
    if product.status == OUT_OF_STOCK_STATUS and not product.is_active:
        return False
    product.status = OUT_OF_STOCK_STATUS
    product.is_active = False
    return True


def relist_restocked_product(product: Product) -> bool:
    """Put a sold-out product back on sale once it has stock. True if changed.

    Only undoes what `mark_product_out_of_stock` did. A product somebody hid
    before it sold out goes back to hidden, not on sale.
    """
    if product.status != OUT_OF_STOCK_STATUS or int(product.stock or 0) <= 0:
        return False
    if getattr(product, "hidden_by", None):
        product.status = "hidden"
        product.is_active = False
        return True
    product.status = "active"
    product.is_active = True
    return True


def _load_vendor_user(db: Session, product: Product) -> User | None:
    if not product.vendor_user_id:
        return None
    return db.get(User, product.vendor_user_id)


def _vendor_wants_inventory_notify(vendor: User) -> bool:
    if hasattr(vendor, "vendor_notify_inventory"):
        return bool(getattr(vendor, "vendor_notify_inventory", True))
    return True


def _notify_vendor_inventory(
    db: Session,
    product: Product,
    *,
    kind: str,
    title: str,
    body: str,
) -> None:
    vendor = _load_vendor_user(db, product)
    if not vendor:
        return
    if not _vendor_wants_inventory_notify(vendor):
        return

    try:
        event = create_notification_event(
            db,
            vendor,
            kind=kind,
            title=title,
            body=body,
            icon="bag-handle-outline",
            accent="warning",
            action_label="Restock",
            route_type="vendor_product",
            route_target_id=product.id,
            image_key=product.image_key,
            image_url=product.image_url,
        )
    except Exception:
        logger.exception("Failed to create inventory notification for %s", product.id)
        event = None

    try:
        if vendor.expo_push_token and vendor.allow_notifications:
            send_expo_push_notification(
                user=vendor,
                title=title,
                body=body,
                data=build_push_data(
                    push_type=kind,
                    route_type="vendor_product",
                    route_target_id=product.id,
                    notification_event=event,
                    extra={
                        "productId": product.id,
                        "stock": product.stock,
                    },
                ),
                channel_id="vendor-inventory",
                sound="default",
            )
    except Exception:
        logger.exception("Failed to send inventory push for product %s", product.id)


def apply_inventory_side_effects(
    db: Session,
    product: Product,
    *,
    previous_stock: int,
) -> bool:
    """Apply hide + alerts after a stock change.

    Returns True when the product visibility/status changed and callers should
    broadcast a catalog update.
    """
    new_stock = max(int(product.stock or 0), 0)
    product.stock = new_stock
    visibility_changed = False

    crossed_to_zero = previous_stock > 0 and new_stock <= 0
    crossed_to_low = (
        previous_stock > LOW_STOCK_THRESHOLD and 0 < new_stock <= LOW_STOCK_THRESHOLD
    )

    if crossed_to_zero:
        visibility_changed = mark_product_out_of_stock(product) or visibility_changed
        _notify_vendor_inventory(
            db,
            product,
            kind="vendor_out_of_stock",
            title="Out of stock",
            body=(
                f"{product.title} is sold out and hidden from shoppers. "
                "Add stock and it goes back on sale."
            ),
        )
    elif crossed_to_low:
        _notify_vendor_inventory(
            db,
            product,
            kind="vendor_low_stock",
            title="Low stock",
            body=f"Only {new_stock} left for {product.title}. Restock soon to avoid going offline.",
        )

    # If stock was already 0 but status was still live, heal visibility.
    if new_stock <= 0 and product.status == "active":
        visibility_changed = mark_product_out_of_stock(product) or visibility_changed

    return relist_restocked_product(product) or visibility_changed


def record_stock_change(
    db: Session,
    product: Product,
    *,
    new_stock: int,
    reason: str,
    reference_type: str | None = None,
    reference_id: str | None = None,
    note: str | None = None,
    actor: User | None = None,
) -> bool:
    """Set product stock, append an inventory ledger row, and run side effects.

    Returns True when catalog visibility/status changed.
    """
    if reason not in INVENTORY_MOVEMENT_REASONS:
        raise ValueError(f"Unsupported inventory movement reason: {reason}")

    previous_stock = max(int(product.stock or 0), 0)
    resolved_stock = max(int(new_stock), 0)
    delta = resolved_stock - previous_stock

    product.stock = resolved_stock

    if delta != 0 or reason in {"system", "manual", "bulk"}:  # noqa: SIM102 (nested for the comment between the conditions)
        # Always ledger non-zero deltas; also ledger explicit manual/bulk/system
        # when stock is set to the same value only if delta != 0.
        if delta != 0:
            db.add(
                InventoryMovement(
                    id=uuid.uuid4(),
                    product_id=product.id,
                    vendor_user_id=product.vendor_user_id,
                    store_id=product.store_id,
                    delta=delta,
                    stock_after=resolved_stock,
                    reason=reason,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    note=(note or None),
                    created_by_user_id=actor.id if actor else None,
                )
            )

    return apply_inventory_side_effects(db, product, previous_stock=previous_stock)


def compute_reserved_stock_map(
    db: Session,
    product_ids: list[str],
) -> dict[str, int]:
    """Sum quantities on open orders for each product id."""
    if not product_ids:
        return {}

    rows = db.execute(
        select(OrderItem.product_id, func.coalesce(func.sum(OrderItem.quantity), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            OrderItem.product_id.in_(product_ids),
            Order.status.in_(OPEN_ORDER_STATUSES),
        )
        .group_by(OrderItem.product_id)
    ).all()

    return {str(product_id): int(total or 0) for product_id, total in rows}


def available_stock(on_hand: int, reserved: int) -> int:
    return max(0, int(on_hand or 0) - int(reserved or 0))

def available_product_ids(db, product_ids: Iterable[str]) -> set[str]:
    """Which of these products a shopper could still buy right now.

    Deliberately the same rule the storefront filters on rather than a looser
    "does the row exist" check: an order line should call a product gone exactly
    when clicking it would land on a dead page, and that is decided by
    `customer_visible_product_filters()`. A product whose shop was suspended is
    unreachable even though its row is perfectly intact, so existence is the
    wrong question.

    One query for the whole set, so rendering an order does not cost a query
    per line.
    """
    wanted = {pid for pid in product_ids if pid}
    if not wanted:
        return set()
    return set(
        db.scalars(
            select(Product.id).where(
                Product.id.in_(wanted),
                customer_visible_product_filters(),
            )
        ).all()
    )

def products_below_their_category_floor(db) -> list[tuple[Product, str, int]]:
    """Every product a category floor is currently hiding, and which floor.

    An admin who sets a floor has just hidden some number of live listings. If
    the only way to discover which is for a vendor to notice their product has
    vanished, the feature is a trap. This is the report that makes the decision
    reversible: see what it costs, then keep the number or change it.

    Returns the product, the category that excluded it, and that floor.
    """
    from app.models.catalog import Category

    rows = db.execute(
        select(Product, Category.title, Category.min_price)
        .join(Category, Category.slug == func.any(Product.category_slugs))
        .where(
            Category.min_price.isnot(None),
            Product.price < Category.min_price,
            Product.is_active.is_(True),
            Product.status == "active",
        )
        .order_by(Product.price.asc())
    ).all()
    return [(product, title, floor) for product, title, floor in rows]
