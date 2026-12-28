"""Plain-words labels for where a delivery is, for each audience.

The rider app shows a four-step run (to the shop, collect, to the customer,
hand over); the shopper and the shop see one sentence. Kept as data so every
endpoint and realtime frame says the same thing.
"""

from __future__ import annotations

from app.models import DeliveryStatus

S = DeliveryStatus

#: status -> (step index 1..4, rider-facing label)
_RIDER_STEPS: dict[str, tuple[int, str]] = {
    S.PENDING_ASSIGNMENT.value: (1, "Waiting for a rider"),
    S.OFFERED.value: (1, "Waiting for a rider"),
    S.ACCEPTED.value: (1, "Head to the shop"),
    S.EN_ROUTE_TO_PICKUP.value: (1, "Head to the shop"),
    S.ARRIVED_AT_PICKUP.value: (2, "Collect the package"),
    S.PICKUP_VERIFICATION.value: (2, "Collect the package"),
    S.PICKED_UP.value: (3, "Deliver to the customer"),
    S.EN_ROUTE_TO_CUSTOMER.value: (3, "Deliver to the customer"),
    S.ARRIVED_AT_CUSTOMER.value: (4, "Hand over the package"),
    S.DELIVERY_VERIFICATION.value: (4, "Hand over the package"),
    S.CUSTOMER_UNAVAILABLE.value: (4, "Customer unavailable"),
    S.DELIVERED.value: (4, "Delivered"),
    S.DELIVERY_FAILED.value: (4, "Delivery failed"),
    S.RETURN_REQUIRED.value: (4, "Return to the shop"),
    S.RETURNING_TO_VENDOR.value: (4, "Return to the shop"),
    S.RETURNED.value: (4, "Returned to the shop"),
    S.CANCELLED.value: (1, "Cancelled"),
    S.DISPUTED.value: (4, "Under review"),
}

#: status -> the sentence a shopper or a shop reads.
_PUBLIC_LABELS: dict[str, str] = {
    S.PENDING_ASSIGNMENT.value: "Finding a rider",
    S.OFFERED.value: "Finding a rider",
    S.ACCEPTED.value: "Rider is heading to the shop",
    S.EN_ROUTE_TO_PICKUP.value: "Rider is heading to the shop",
    S.ARRIVED_AT_PICKUP.value: "Rider is at the shop",
    S.PICKUP_VERIFICATION.value: "Rider is at the shop",
    S.PICKED_UP.value: "Rider has your order",
    S.EN_ROUTE_TO_CUSTOMER.value: "Rider is on the way to you",
    S.ARRIVED_AT_CUSTOMER.value: "Rider has arrived",
    S.DELIVERY_VERIFICATION.value: "Rider has arrived",
    S.CUSTOMER_UNAVAILABLE.value: "Rider couldn't reach you",
    S.DELIVERED.value: "Delivered",
    S.DELIVERY_FAILED.value: "Delivery didn't go through",
    S.RETURN_REQUIRED.value: "Going back to the shop",
    S.RETURNING_TO_VENDOR.value: "Going back to the shop",
    S.RETURNED.value: "Returned to the shop",
    S.CANCELLED.value: "Delivery cancelled",
    S.DISPUTED.value: "Under review",
}


#: Where the shop needs different words from the shopper.
_SHOP_LABELS: dict[str, str] = {
    S.ACCEPTED.value: "Rider is on the way to your shop",
    S.EN_ROUTE_TO_PICKUP.value: "Rider is on the way to your shop",
    S.ARRIVED_AT_PICKUP.value: "Rider is at your shop",
    S.PICKUP_VERIFICATION.value: "Rider is at your shop",
    S.PICKED_UP.value: "Rider has the package",
    S.EN_ROUTE_TO_CUSTOMER.value: "Rider is on the way to the customer",
    S.ARRIVED_AT_CUSTOMER.value: "Rider is with the customer",
    S.DELIVERY_VERIFICATION.value: "Rider is with the customer",
    S.CUSTOMER_UNAVAILABLE.value: "Rider couldn't reach the customer",
    S.RETURN_REQUIRED.value: "Coming back to your shop",
    S.RETURNING_TO_VENDOR.value: "Coming back to your shop",
    S.RETURNED.value: "Returned to your shop",
}


def rider_step(status: str) -> dict:
    index, label = _RIDER_STEPS.get(status, (1, status.replace("_", " ").capitalize()))
    return {"index": index, "label": label}


def public_step_label(status: str) -> str:
    return _PUBLIC_LABELS.get(status, status.replace("_", " ").capitalize())


def shop_step_label(status: str) -> str:
    return _SHOP_LABELS.get(status) or public_step_label(status)
