from __future__ import annotations

import uuid
from collections import defaultdict

from app.core.config import settings
from app.models import Order, OrderItem


def round_money(value: float) -> float:
    return round(float(value or 0), 2)


#: Largest amount that can be stored as subunits.
#:
#: `payment_transactions.amount_subunit` is a Postgres `integer`, so it tops out at 2^31-1
#: subunits -- GHS 21,474,836.47. Nothing checked this: a quotation sent for 99,999,999 was
#: accepted, became a booking for that amount, and then checkout died inside `db.commit()`
#: with `NumericValueOutOfRange: integer out of range` and returned 500 to the customer.
#:
#: A limit of the storage, not a judgement about how large a job may be -- which is why it is
#: derived here rather than picked.
MAX_SUBUNIT = 2**31 - 1
MAX_AMOUNT = MAX_SUBUNIT / 100


def amount_to_subunit(value: float) -> int:
    return int(round(float(value or 0) * 100))


def amount_from_subunit(value: int | None) -> float:
    return round_money((value or 0) / 100)



def _apportion_discount(
    eligible_by_vendor: dict[uuid.UUID, float],
    *,
    discount_pool: float,
    eligible_subtotal: float,
) -> dict[uuid.UUID, float]:
    """Split a discount across vendors so the parts sum to the whole.

    Rounding each vendor's share independently does not add up. Three vendors
    splitting GHS 10.00 each get 3.33, totalling 9.99 — so the vendors' gross
    came to 90.01 against a 90.00 order and ODOS settled a pesewa it never
    collected. Small, but on every multi-vendor discounted order, and invisible
    to any balance check because each individual record is self-consistent.

    Apportioned in integer pesewas by the largest-remainder method: floor every
    share, then hand the leftover pesewas to whoever was rounded down hardest.
    The total is exact by construction, and working in integers means the
    arithmetic carries no float error of its own.
    """
    if discount_pool <= 0 or eligible_subtotal <= 0:
        return {}

    pool_pesewas = int(round(discount_pool * 100))
    total_eligible_pesewas = int(round(eligible_subtotal * 100))
    if pool_pesewas <= 0 or total_eligible_pesewas <= 0:
        return {}

    # A discount can exceed what it applies to (a large fixed-amount voucher on
    # a small basket). Cap it so no vendor is allocated a negative gross.
    pool_pesewas = min(pool_pesewas, total_eligible_pesewas)

    vendor_pesewas = {
        vendor_id: int(round(amount * 100))
        for vendor_id, amount in eligible_by_vendor.items()
        if amount > 0
    }
    if not vendor_pesewas:
        return {}

    shares: dict[uuid.UUID, int] = {}
    remainders: list[tuple[int, uuid.UUID]] = []
    for vendor_id, amount_pesewas in vendor_pesewas.items():
        exact = amount_pesewas * pool_pesewas
        shares[vendor_id] = exact // total_eligible_pesewas
        remainders.append((exact % total_eligible_pesewas, vendor_id))

    leftover = pool_pesewas - sum(shares.values())
    # Largest remainder first; vendor id breaks ties so the result is stable
    # rather than dependent on dict ordering.
    remainders.sort(key=lambda pair: (-pair[0], str(pair[1])))
    for index in range(leftover):
        _, vendor_id = remainders[index % len(remainders)]
        shares[vendor_id] += 1

    # Never allocate a vendor more discount than they have goods for.
    for vendor_id in shares:
        shares[vendor_id] = min(shares[vendor_id], vendor_pesewas[vendor_id])

    return {vendor_id: pesewas / 100 for vendor_id, pesewas in shares.items()}


def vendor_funded_discount(order: Order) -> float:
    """The part of the order's discount that comes off vendor gross.

    Vouchers are vendor-funded under the standing policy. Platform-funded
    lines -- today only the loyalty tier discount -- are ODOS's own cost:
    the customer pays less, the vendor is settled as if the line did not
    exist, and the difference comes out of ODOS's side of the ledger.

    Derived from the promotion breakdown stored on the order at creation,
    so settlement months later cannot drift from what checkout computed.
    Orders from before the breakdown existed (or with none recorded) treat
    the whole discount as vendor-funded, which is exactly what the old code
    assumed everywhere.
    """
    total = float(order.discount_amount or 0)
    raw = getattr(order, "promotion_breakdown", None)
    breakdown = raw if isinstance(raw, dict) else None
    if not breakdown:
        return total
    applied = breakdown.get("applied_promotions")
    if not isinstance(applied, list):
        return total
    platform = 0.0
    for line in applied:
        if isinstance(line, dict) and line.get("funding") == "platform":
            try:
                platform += float(line.get("discount_amount") or 0)
            except (TypeError, ValueError):
                continue
    return max(0.0, round_money(total - platform))


def vendor_allocation_map(
    order: Order,
    *,
    vendor_scope: set[uuid.UUID] | None = None,
    commission_rate: float | None = None,
    voucher_store_id: str | None = None,
) -> dict[uuid.UUID, dict[str, float]]:
    """Each vendor's subtotal, discount share, gross, commission and net.

    Orders placed since D11 carry each line's discount share, fixed at
    creation; the vendor's share is just the sum over their lines. Older
    orders are apportioned here, always over *every* vendor first and only
    then narrowed to `vendor_scope`. Apportioning within the scope gave the
    one vendor in scope the whole order discount when a package settled on
    its own (BIZ-023).
    """
    from app.services.discount_allocation import has_stored_allocation

    # Every vendor's subtotal; the scope is applied to the result at the end.
    grouped_subtotals: dict[uuid.UUID, float] = defaultdict(float)
    for item in order.items:
        if not item.vendor_user_id:
            continue
        grouped_subtotals[item.vendor_user_id] += float(item.line_total)

    effective_commission_rate = (
        float(settings.vendor_commission_rate)
        if commission_rate is None
        else float(commission_rate)
    )

    discount_pool = vendor_funded_discount(order)
    if voucher_store_id:
        eligible_subtotal = sum(
            float(item.line_total)
            for item in order.items
            if item.store_id == voucher_store_id
        )
    else:
        eligible_subtotal = float(order.subtotal_amount or 0)

    # How much of the discount each vendor is eligible to absorb. A
    # store-scoped voucher only touches that store's lines.
    eligible_by_vendor: dict[uuid.UUID, float] = {}
    for vendor_user_id, subtotal in grouped_subtotals.items():
        if voucher_store_id:
            eligible_by_vendor[vendor_user_id] = sum(
                float(item.line_total)
                for item in order.items
                if item.vendor_user_id == vendor_user_id
                and item.store_id == voucher_store_id
            )
        else:
            eligible_by_vendor[vendor_user_id] = subtotal

    if has_stored_allocation(order):
        stored: dict[uuid.UUID, int] = defaultdict(int)
        for item in order.items:
            if item.vendor_user_id:
                stored[item.vendor_user_id] += int(round(float(getattr(item, "vendor_discount_allocated", 0) or 0) * 100))
        discount_shares = {vendor_id: pesewas / 100 for vendor_id, pesewas in stored.items()}
    else:
        discount_shares = _apportion_discount(
            eligible_by_vendor,
            discount_pool=discount_pool,
            eligible_subtotal=eligible_subtotal,
        )

    allocations: dict[uuid.UUID, dict[str, float]] = {}
    for vendor_user_id, subtotal in grouped_subtotals.items():
        if vendor_scope and vendor_user_id not in vendor_scope:
            continue
        discount_share = discount_shares.get(vendor_user_id, 0.0)
        # Rounded in turn, so what the shop is shown adds up to the pesewa.
        gross_amount = round_money(max(subtotal - discount_share, 0.0))
        commission_amount = round_money(gross_amount * effective_commission_rate)
        net_amount = max(gross_amount - commission_amount, 0.0)
        allocations[vendor_user_id] = {
            "subtotal": round_money(subtotal),
            "discount_share": round_money(discount_share),
            "gross_amount": gross_amount,
            "commission_amount": commission_amount,
            "net_amount": round_money(net_amount),
        }

    return allocations


def voucher_store_id_for(db, order: Order) -> str | None:
    """The store a store-scoped voucher on this order is limited to, if any.

    One lookup for settlement, refunds and reversals, so none of them can
    apportion the discount differently from the others (BIZ-006).
    """
    if not getattr(order, "voucher_id", None) or db is None:
        return None
    from app.models import Voucher

    voucher = db.get(Voucher, order.voucher_id)
    if voucher is not None and voucher.scope == "store" and voucher.store_id:
        return voucher.store_id
    return None


def _line_vendor_discount(order: Order, order_item: OrderItem, *, voucher_store_id: str | None) -> float:
    """This line's part of the vendor-funded discount -- the same figure settlement used.

    The vendor's share comes from `vendor_allocation_map`, exactly as at
    settlement, and is spread over that vendor's *eligible* lines by value: for
    a store-scoped voucher only lines from that store absorb any of it.
    """
    stored_vendor_part = getattr(order_item, "vendor_discount_allocated", None)
    if stored_vendor_part is not None:
        return float(stored_vendor_part)
    vendor_id = order_item.vendor_user_id
    funded = vendor_funded_discount(order)
    if funded <= 0:
        return 0.0
    if vendor_id is None:
        subtotal = float(order.subtotal_amount or 0)
        return (float(order_item.line_total) / subtotal) * funded if subtotal > 0 else 0.0
    if voucher_store_id and order_item.store_id != voucher_store_id:
        return 0.0
    allocation = vendor_allocation_map(order, voucher_store_id=voucher_store_id).get(vendor_id)
    if not allocation:
        return 0.0
    eligible_total = sum(
        float(item.line_total)
        for item in order.items
        if item.vendor_user_id == vendor_id
        and (not voucher_store_id or item.store_id == voucher_store_id)
    )
    if eligible_total <= 0:
        return 0.0
    return allocation["discount_share"] * float(order_item.line_total) / eligible_total


def line_paid_amount(
    order: Order,
    order_item: OrderItem,
    quantity: int,
    *,
    voucher_store_id: str | None = None,
    units_before: int = 0,
) -> float:
    """What the shopper actually paid for `quantity` units of this line (BIZ-005).

    Line value, less this line's share of the vendor-funded discount (as
    settled) and of any platform-funded discount (spread over the basket by
    value). Delivery is not included: it is refunded by policy, not per item.
    """
    from app.services.discount_allocation import to_pesewas, units_portion

    line_total = float(order_item.line_total or 0)
    stored_discount = getattr(order_item, "discount_allocated", None)
    if stored_discount is not None:
        paid_for_line = max(line_total - float(stored_discount), 0.0)
    else:
        vendor_part = _line_vendor_discount(order, order_item, voucher_store_id=voucher_store_id)
        platform_pool = max(float(order.discount_amount or 0) - vendor_funded_discount(order), 0.0)
        subtotal = float(order.subtotal_amount or 0)
        platform_part = (line_total / subtotal) * platform_pool if subtotal > 0 else 0.0
        paid_for_line = max(line_total - vendor_part - platform_part, 0.0)
    # Cumulative over the line's earlier returns, so unit-by-unit returns add
    # up to exactly what was paid (BIZ-027).
    pesewas = units_portion(
        to_pesewas(paid_for_line), int(order_item.quantity or 1), quantity, units_before=units_before
    )
    return pesewas / 100


def return_reversal_breakdown(
    order: Order,
    order_item: OrderItem,
    quantity: int,
    *,
    commission_rate: float | None = None,
    voucher_store_id: str | None = None,
    units_before: int = 0,
    share: float = 1.0,
) -> dict[str, float]:
    """What to take back from the vendor for returned units.

    Exactly what settlement credited for them: the line's gross after its share
    of the vendor-funded discount from the same `vendor_allocation_map` call.
    It used to spread the discount over the whole basket, ignoring a
    store-scoped voucher, so the store that funded the voucher was charged for
    another store's share and the other store kept part of a refunded sale
    (BIZ-006).

    `share` is the part of their price the customer got back: a shop pays for
    half a refund when half is what was refunded.
    """
    effective_commission_rate = (
        float(settings.vendor_commission_rate)
        if commission_rate is None
        else float(commission_rate)
    )
    line_discount_share = _line_vendor_discount(order, order_item, voucher_store_id=voucher_store_id)

    from app.services.discount_allocation import amount_for_units, to_pesewas

    gross_line_amount = max(float(order_item.line_total) - line_discount_share, 0.0)
    line_quantity = max(int(order_item.quantity or 1), 1)
    gross_pesewas = to_pesewas(gross_line_amount)

    # Cumulative, like refunds: consecutive partial returns add up to exactly
    # the line's settled gross, and commission follows the same running total.
    def _gross(units: int) -> int:
        return amount_for_units(gross_pesewas, line_quantity, units)

    def _commission(units: int) -> int:
        return int(round(_gross(units) * effective_commission_rate))

    after = units_before + quantity
    refund_gross_amount = round_money((_gross(after) - _gross(units_before)) / 100 * share)
    refund_commission_amount = round_money((_commission(after) - _commission(units_before)) / 100 * share)
    refund_net_amount = round_money(max(refund_gross_amount - refund_commission_amount, 0.0))
    return {
        "gross_amount": refund_gross_amount,
        "commission_amount": refund_commission_amount,
        "net_amount": refund_net_amount,
    }
