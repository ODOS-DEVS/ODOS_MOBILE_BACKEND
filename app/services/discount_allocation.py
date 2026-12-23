"""One allocation for every discount (decision D11).

Each discount on an order (platform voucher, store voucher, stacked vouchers,
loyalty) is split across the order's lines once, when the order is created.
The split is done in integer pesewas with largest-remainder rounding, so the
line shares add up exactly to the discount. Settlement, refunds and reversals
read the stored shares and never recompute them.

Before this, every consumer apportioned the discount again at its own moment
and in its own scope. Three bugs followed:

* BIZ-023: a package settled on its own took the *whole* order discount.
  `_apportion_discount` gave every leftover pesewa to the only vendor in
  scope. Each vendor on a multi-vendor platform-voucher order was charged the
  full discount.
* BIZ-024: only the primary voucher's store scope was known, so a stacked
  store voucher was spread over every vendor.
* BIZ-027: each partial return rounded its share on its own. Returning a
  92.99 line one unit at a time refunded 93.00.

Eligibility uses the same rule checkout priced the voucher with
(`promotion_service._line_is_eligible`). A store voucher lands only on that
store's lines; a platform voucher lands on every eligible line in proportion
to value.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

from sqlalchemy.orm import Session

from app.models import Order, OrderItem

logger = logging.getLogger(__name__)


def to_pesewas(value) -> int:
    return int(round(float(value or 0) * 100))


def split_pesewas(pool: int, weights: dict[object, int]) -> dict[object, int]:
    """Split `pool` over `weights` by largest remainder. Exact and capped at each weight.

    Ties are broken by key order, so the result is deterministic.
    """
    weights = {key: weight for key, weight in weights.items() if weight > 0}
    total = sum(weights.values())
    if pool <= 0 or total <= 0:
        return dict.fromkeys(weights, 0)
    pool = min(pool, total)
    shares: dict[object, int] = {}
    remainders: list[tuple[int, int, object]] = []
    for index, (key, weight) in enumerate(weights.items()):
        exact = weight * pool
        shares[key] = exact // total
        remainders.append((exact % total, -index, key))
    leftover = pool - sum(shares.values())
    remainders.sort(reverse=True)
    for _, _, key in remainders[:leftover]:
        shares[key] += 1
    return shares


def _applied_promotions(order: Order) -> list[dict]:
    raw = order.promotion_breakdown if isinstance(order.promotion_breakdown, dict) else None
    applied = (raw or {}).get("applied_promotions")
    if isinstance(applied, list) and applied:
        return [promo for promo in applied if isinstance(promo, dict)]
    if float(order.discount_amount or 0) > 0:
        # No breakdown recorded: one vendor-funded discount on the primary voucher.
        return [{
            "voucher_id": str(order.voucher_id) if order.voucher_id else "",
            "discount_amount": float(order.discount_amount or 0),
            "funding": "vendor",
        }]
    return []


def allocate_order_discounts(db: Session, order: Order) -> None:
    """Store each line's share of every discount on `order`. Idempotent."""
    from app.models import Voucher
    from app.services.promotion_service import _line_is_eligible, _product_metadata_map

    items: list[OrderItem] = list(order.items)
    if not items:
        return
    keys = {id(item): item for item in items}
    remaining = {id(item): to_pesewas(item.line_total) for item in items}
    total_share = {id(item): 0 for item in items}
    vendor_share = {id(item): 0 for item in items}

    meta = _product_metadata_map(db, [SimpleNamespace(product_id=item.product_id) for item in items])

    unallocated = 0
    for promo in _applied_promotions(order):
        pool = to_pesewas(promo.get("discount_amount"))
        if pool <= 0:
            continue
        voucher = None
        raw_id = str(promo.get("voucher_id") or "").strip()
        if raw_id:
            try:
                voucher = db.get(Voucher, uuid.UUID(raw_id))
            except ValueError:
                voucher = None

        def eligible(item: OrderItem, voucher: Voucher | None = voucher) -> bool:
            if voucher is None:
                return True
            return _line_is_eligible(
                voucher,
                SimpleNamespace(product_id=item.product_id, quantity=item.quantity),
                product_meta=meta.get(item.product_id, {"store_id": item.store_id}),
                unit_price=float(item.unit_price or 0),
            )

        candidates = {key: remaining[key] for key, item in keys.items() if remaining[key] > 0 and eligible(item)}
        if not candidates:
            # The voucher was priced against lines that no longer qualify
            # (settings changed since checkout). The shopper already got the
            # discount, so it still has to sit on some line.
            candidates = {key: value for key, value in remaining.items() if value > 0}
        shares = split_pesewas(pool, candidates)
        unallocated += pool - sum(shares.values())
        vendor_funded = (promo.get("funding") or "vendor") != "platform"
        for key, share in shares.items():
            remaining[key] -= share
            total_share[key] += share
            if vendor_funded:
                vendor_share[key] += share

    if unallocated:
        logger.warning("Order %s: %s pesewas of discount exceed its lines", order.order_number, unallocated)

    for key, item in keys.items():
        item.discount_allocated = total_share[key] / 100
        item.vendor_discount_allocated = vendor_share[key] / 100


def has_stored_allocation(order: Order) -> bool:
    items = list(order.items)
    return bool(items) and all(getattr(item, "vendor_discount_allocated", None) is not None for item in items)


def amount_for_units(total_pesewas: int, quantity: int, units: int) -> int:
    """The pesewas of `total_pesewas` that `units` of `quantity` carry.

    Cumulative, so consecutive partial returns telescope. Returning 1, then
    1, then 1 of a 3-unit line adds up to exactly the line (BIZ-027).
    """
    quantity = max(int(quantity or 1), 1)
    units = min(max(int(units or 0), 0), quantity)
    if units == quantity:
        return total_pesewas
    return (total_pesewas * units * 2 + quantity) // (2 * quantity)


def units_portion(total_pesewas: int, quantity: int, units: int, *, units_before: int = 0) -> int:
    """Pesewas for `units` more units, given `units_before` already taken out."""
    return amount_for_units(total_pesewas, quantity, units_before + units) - amount_for_units(
        total_pesewas, quantity, units_before
    )
