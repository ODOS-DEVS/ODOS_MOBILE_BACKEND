"""Rules for price negotiation, kept away from the controllers that call them.

Everything here answers one of two questions: is this move allowed, and what
price does it settle on. Nothing here trusts a number that arrived from a
browser — prices are read from the product row and the agreement row.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Product
from app.models.negotiation import (
    AgreementStatus,
    NegotiationAgreement,
    NegotiationStatus,
    OfferStatus,
    PriceNegotiation,
)
from app.services.money_text import cedis
from app.services.order_state_service import SETTLED_PAYMENT_STATUSES

#: References a human can read down the phone during a dispute.
_REFERENCE_ALPHABET = "0123456789"


def _reference(prefix: str) -> str:
    return f"{prefix}-{''.join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))}"


def negotiation_reference() -> str:
    return _reference("NEG")


def agreement_reference() -> str:
    return _reference("AGR")


def agreement_expiry(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    return current + timedelta(hours=max(1, int(settings.negotiation_agreement_hours)))


def product_accepts_negotiation(product: Product) -> bool:
    """Whether a *new* negotiation may be opened on this product.

    Deliberately not the same question as whether an existing agreement is still
    good: a vendor switching negotiation off stops new haggling, but a deal they
    already shook hands on stays honoured until it expires on its own.
    """
    return bool(product.is_negotiable) and product.is_active and product.status == "active"


def max_negotiable_quantity(product: Product) -> int:
    """Upper bound on an offer's quantity: the vendor's cap, then stock."""
    cap = product.negotiation_max_quantity or product.stock or 1
    return max(1, min(int(cap), int(product.stock or 0) or int(cap)))


def validate_offer(
    product: Product,
    *,
    unit_price: float,
    quantity: int,
    todays_price: float,
) -> None:
    """Reject an offer that could never become a valid order, or that beats nothing.

    `todays_price` is what anyone pays now, sales included. Agreeing to more
    than that would cost the shopper money.

    The vendor's floor is checked here but never named in the error: telling a
    shopper "too low, the minimum is 420" hands them the vendor's private
    position, which is exactly what `min_acceptable_price` must not leak.
    """
    if unit_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter an offer above zero.",
        )
    if unit_price > todays_price:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"That is above today's price of {cedis(todays_price)}, which anyone can pay.",
        )
    if quantity < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Choose at least one unit.",
        )
    ceiling = max_negotiable_quantity(product)
    if quantity > ceiling:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"You can negotiate for up to {ceiling} of these at a time.",
        )


def offer_clears_floor(product: Product, unit_price: int) -> bool:
    """Whether an offer meets the vendor's private minimum.

    Used only to decide whether ODOS may auto-accept. An offer below the floor
    is still delivered to the vendor, who may take it anyway — the floor is a
    guide for automation, not a wall.
    """
    floor = product.min_acceptable_price
    return floor is None or unit_price >= int(floor)


def agreement_is_live(agreement: NegotiationAgreement, *, now: datetime | None = None) -> bool:
    current = now or datetime.now(UTC)
    expires = agreement.expires_at
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return agreement.status == AgreementStatus.ACCEPTED.value and bool(expires and expires > current)


def expire_stale_agreements(db: Session, *, now: datetime | None = None) -> int:
    """Flip agreements whose deadline has passed. Returns how many moved.

    Called on read rather than by a scheduler so a stale row can never be seen
    as live, even on an instance where no background job is running.
    """
    current = now or datetime.now(UTC)
    rows = list(
        db.scalars(
            select(NegotiationAgreement).where(
                NegotiationAgreement.status == AgreementStatus.ACCEPTED.value,
                NegotiationAgreement.expires_at <= current,
            )
        ).all()
    )
    for row in rows:
        row.status = AgreementStatus.EXPIRED.value
        negotiation = db.get(PriceNegotiation, row.negotiation_id)
        if negotiation and negotiation.status == NegotiationStatus.AGREED.value:
            negotiation.status = NegotiationStatus.EXPIRED.value
    if rows:
        db.commit()
    return len(rows)


def live_agreement_for(
    db: Session,
    *,
    customer_user_id,
    product_id: str,
    selected_color: str | None = None,
    selected_size: str | None = None,
    now: datetime | None = None,
) -> NegotiationAgreement | None:
    """This shopper's usable agreement for this exact variant, if any.

    Looked up from the authenticated user and the product, never from anything
    the browser sent — which is what makes an agreement impossible to borrow,
    forge or point at a different product.
    """
    current = now or datetime.now(UTC)
    rows = list(
        db.scalars(
            select(NegotiationAgreement)
            .where(
                NegotiationAgreement.customer_user_id == customer_user_id,
                NegotiationAgreement.product_id == product_id,
                NegotiationAgreement.status == AgreementStatus.ACCEPTED.value,
                NegotiationAgreement.expires_at > current,
            )
            .order_by(NegotiationAgreement.accepted_at.desc())
        ).all()
    )
    for row in rows:
        # A deal struck on the red one does not buy the blue one.
        if (row.selected_color or None) != (selected_color or None):
            continue
        if (row.selected_size or None) != (selected_size or None):
            continue
        return row
    return None


def latest_pending_offer(negotiation: PriceNegotiation):
    for offer in reversed(negotiation.offers):
        if offer.status == OfferStatus.PENDING.value:
            return offer
    return None


def release_agreements_for_unpaid_order(db: Session, order) -> int:
    """Give a shopper back the deal their failed payment spent. Returns how many.

    `_consume_negotiated_agreements` marks an agreement `used` when the order is
    created, which is what stops two checkouts spending the same one. Nothing
    ever undid it, so an order that was never paid for kept the agreement
    forever.

    Reproduced end to end: a shopper negotiated a speaker from GH₵180 to GH₵150,
    checked out, and their payment failed. The agreement stayed `used`, and
    their next attempt was refused with "Some item prices changed. Refresh your
    cart and try again." -- a message that is both unhelpful and untrue. The
    price had not changed; their own agreement had been eaten by a declined
    card. The vendor lost the sale too, and neither side did anything wrong.

    Only for orders that were never paid. A paid order that is later cancelled
    or refunded keeps its agreement spent: the deal was struck and honoured, and
    whether a refund should also restore the negotiated price is a commercial
    question, not a cleanup. Guarded on `order_id` as well as status so a
    release can only ever return an agreement this order actually spent.
    """
    if getattr(order, "payment_status", None) in SETTLED_PAYMENT_STATUSES:
        return 0

    result = db.execute(
        update(NegotiationAgreement)
        .where(
            NegotiationAgreement.order_id == str(order.id),
            NegotiationAgreement.status == AgreementStatus.USED.value,
        )
        .values(
            status=AgreementStatus.ACCEPTED.value,
            order_id=None,
            order_number=None,
            used_at=None,
        )
    )
    return int(result.rowcount or 0)


def give_back_agreements(db: Session, order) -> int:
    """Release what an unpaid order was holding, and reopen those deals for checkout."""
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        return 0
    db.execute(
        update(PriceNegotiation)
        .where(
            PriceNegotiation.id.in_(
                select(NegotiationAgreement.negotiation_id).where(NegotiationAgreement.order_id == str(order.id))
            ),
            PriceNegotiation.status == NegotiationStatus.COMPLETED.value,
        )
        .values(status=NegotiationStatus.AGREED.value)
        .execution_options(synchronize_session=False)
    )
    return release_agreements_for_unpaid_order(db, order)


def take_agreement(db: Session, order, agreement_id, *, honour_lapsed: bool = False) -> bool:
    """Spend one agreement on this order. False when another order already has it.

    The update only matches while the agreement is unspent, so of two orders
    racing for it exactly one wins.
    """
    unspent = [AgreementStatus.ACCEPTED.value]
    if honour_lapsed:
        unspent.append(AgreementStatus.EXPIRED.value)
    negotiation_id = db.scalar(
        update(NegotiationAgreement)
        .where(
            NegotiationAgreement.id == agreement_id,
            NegotiationAgreement.status.in_(unspent),
            NegotiationAgreement.order_id.is_(None),
        )
        .values(
            status=AgreementStatus.USED.value,
            order_id=str(order.id),
            order_number=order.order_number,
            used_at=datetime.now(UTC),
        )
        .returning(NegotiationAgreement.negotiation_id)
    )
    if negotiation_id is None:
        return False
    negotiation = db.get(PriceNegotiation, negotiation_id)
    if negotiation:
        negotiation.status = NegotiationStatus.COMPLETED.value
    return True


def retake_agreements_for_paid_order(db: Session, order) -> bool:
    """Spend again what a failed payment gave back, now that the money has arrived.

    The shopper paid the price they checked out with, so a deal that lapsed in
    the meantime still counts. One that has paid for another order does not.
    """
    wanted = {item.negotiated_agreement_id for item in order.items if item.negotiated_agreement_id}
    if not wanted:
        return True
    held = set(
        db.scalars(
            select(NegotiationAgreement.id).where(
                NegotiationAgreement.id.in_(wanted), NegotiationAgreement.order_id == str(order.id)
            )
        ).all()
    )
    # Every one is taken, also after one fails: `all` on its own would stop there.
    taken = [take_agreement(db, order, one, honour_lapsed=True) for one in sorted(wanted - held)]
    return all(taken)
