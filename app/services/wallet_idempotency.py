"""Keys that make each wallet credit happen once (D22, BIZ-040/041).

A credit tied to a booking or order carries one of these keys in
`idempotency_key`, which is unique in the database. Callers still lock and
re-check first, so a repeat is normally a quiet no-op. The key is the floor
under that: if a lock is ever missed, the second insert fails instead of
paying twice.
"""

from __future__ import annotations


def booking_refund(booking_id) -> str:
    return f"booking_refund:{booking_id}"


def booking_earning(booking_id) -> str:
    return f"booking_earning:{booking_id}"


def order_refund(refund_id) -> str:
    return f"order_refund:{refund_id}"


def return_credit(return_request_id) -> str:
    return f"return:{return_request_id}"


def sale_settlement(order_id, vendor_user_id) -> str:
    return f"sale_settlement:{order_id}:{vendor_user_id}"


def lost_package(delivery_id) -> str:
    return f"lost_package:{delivery_id}"


def refund_reversal(return_request_id, vendor_user_id) -> str:
    return f"refund_reversal:{return_request_id}:{vendor_user_id}"


def duplicate_reversal(original_transaction_id) -> str:
    return f"duplicate_reversal:{original_transaction_id}"
