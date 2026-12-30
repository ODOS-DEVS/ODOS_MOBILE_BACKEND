"""Who a notification is for.

A shopper whose vendor application is suspended was seeing "New order
received -- tap to fulfil now" and "added GHS 0.99 to your vendor wallet" in
the same bell as their own order updates. Two businesses' worth of events in
one feed, one of which they are not currently allowed to act on.

Classified by kind rather than by a column somebody has to remember to set, so
a notification raised anywhere in the codebase lands in the right feed without
its author thinking about it.

Deliberately a list of what is *vendor*, with everything else treated as a
shopper's. Getting it wrong in that direction leaves a vendor event in the
shopper feed, which is the situation today and visibly odd. Getting it wrong
the other way hides something a shopper needed -- an order update, a refund,
a delivery -- and they never learn it existed.
"""

from __future__ import annotations

SHOPPER = "shopper"
VENDOR = "vendor"

#: A shopper's own order moving through fulfilment. Used to be raised as
#: "vendor_order_update" -- a vendor kind -- so every confirmed / preparing /
#: out-for-delivery update was filtered out of the shopper's feed (INT-001).
#: The recipient decides the audience (decision D8): an event addressed to the
#: buyer gets a buyer kind.
ORDER_STATUS_UPDATE_KIND = "order_status_update"

#: Events about running a shop: orders to fulfil, money earned, stock, payouts,
#: and the shop's own standing on ODOS.
VENDOR_KINDS: frozenset[str] = frozenset(
    {
        # The shop's own lifecycle
        "vendor_approved",
        "vendor_rejected",
        "vendor_departing",
        "store_reference",
        # Orders, from the side that has to pack them
        "vendor_order_received",
        "vendor_order_update",
        "vendor_order_acknowledged",
        "vendor_return_requested",
        "customer_payment_received",
        "delivery_problem_reported",
        # Stock
        "vendor_product_approved",
        "vendor_product_rejected",
        "vendor_low_stock",
        "vendor_out_of_stock",
        # Money owed to, or taken from, the shop
        "sale_settlement",
        "platform_commission_earned",
        "platform_commission_reversed",
        "processor_fee_recorded",
        "vendor_liability_reserved",
        "vendor_delivery_fee_reserved",
        "vendor_liability_reversed",
        "vendor_payout_paid",
        "withdrawal_requested",
        "withdrawal_updated",
        "withdrawal_rejected",
        "withdrawal_failed",
        # Merchandising the shop opts into
        "vendor_campaign_invite",
        "vendor_voucher_expiring_unused",
        "admin_campaign_opt_in",
        # Service work, from the provider's side
        "booking_request",
        "booking_earning",
        "booking_released",
        "booking_review",
    }
)

#: Carries the code that proves the customer has their package.
DELIVERY_CODE = "delivery_code"

#: These quote what somebody wrote in a private chat, or a code only the
#: customer should hold. They belong to the person they were sent to; an admin
#: reads a conversation through support or a report, where the permission is
#: checked, never through a feed of everyone's alerts.
PRIVATE_KINDS: frozenset[str] = frozenset(
    {"customer_chat_message", "vendor_chat_message", "support_chat_message", DELIVERY_CODE}
)


#: Step-by-step delivery news. Each one speaks to the person it was sent to
#: ("Your rider has arrived. Give them your code").
_DELIVERY_NEWS = ("delivery_", "courier_", "rider_")


def is_delivery_news_for_someone_else(kind: str, *, recipient_is_staff: bool) -> bool:
    """Delivery news written to a shopper, shop or rider, so not a staff alert.

    Staff get their own alert when a delivery needs them.
    """
    if recipient_is_staff:
        return False
    name = (kind or "").strip().lower()
    return name == "vendor_order_update" or name.startswith(_DELIVERY_NEWS)


def audience_for(kind: str) -> str:
    """`vendor` for shop business, `shopper` for everything else.

    The `vendor_` prefix is honoured as well as the explicit set, so a kind
    added later with that prefix is filed correctly without anyone editing this
    file -- which is the failure mode a hand-maintained list invites.
    """
    name = (kind or "").strip().lower()
    if name in VENDOR_KINDS or name.startswith("vendor_"):
        return VENDOR
    return SHOPPER
