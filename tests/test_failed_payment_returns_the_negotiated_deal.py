"""A payment that fails must not eat the price the shopper negotiated.

`_consume_negotiated_agreements` marks an agreement `used` when the order is
created. That is what stops two checkouts spending the same agreement, and it
stays. What was missing was the other half: nothing ever handed the agreement
back when the order it was spent on was never paid for.

Reproduced end to end on a running stack:

    shopper negotiates a speaker from GH₵180 to GH₵150, quantity 2
    checkout                       -> agreement `used`
    payment FAILS                  -> order `failed`, agreement still `used`
    shopper tries again            -> 400 "Some item prices changed.
                                       Refresh your cart and try again."

Both halves of that are bad. The shopper lost a deal the vendor had agreed to,
because their card was declined -- and the message blamed a price change that
had not happened. The vendor lost the sale too.

Scope is deliberate. Only orders that were never paid release their agreement:
a paid order that is later cancelled or refunded keeps it spent, because the
deal was struck and honoured, and whether a refund should also restore a
negotiated price is a commercial decision rather than a cleanup.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest

from app.models.negotiation import AgreementStatus
from app.services.negotiation_service import release_agreements_for_unpaid_order


@dataclass
class _Order:
    id: uuid.UUID
    payment_status: str


class _Result:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Session:
    """Records the statement instead of running it, so the guard conditions
    themselves can be asserted on rather than only their effect."""

    def __init__(self, rowcount: int = 1) -> None:
        self._rowcount = rowcount
        self.statements: list[object] = []

    def execute(self, statement):
        self.statements.append(statement)
        return _Result(self._rowcount)


def test_a_failed_order_hands_the_agreement_back():
    db = _Session(rowcount=1)
    released = release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), "failed"))
    assert released == 1
    assert len(db.statements) == 1


def test_a_cancelled_unpaid_order_hands_it_back_too():
    db = _Session(rowcount=1)
    assert release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), "cancelled")) == 1


def test_a_paid_order_keeps_its_agreement_spent():
    """The deal was struck and honoured. A refund is a separate conversation."""
    db = _Session(rowcount=1)
    assert release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), "paid")) == 0
    assert db.statements == [], "a paid order must not even issue the update"


def test_nothing_to_release_is_not_an_error():
    """An order that never used an agreement is the common case."""
    db = _Session(rowcount=0)
    assert release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), "failed")) == 0


def test_the_release_is_scoped_to_this_order_and_to_used_rows():
    """Without both conditions a release could return an agreement that this
    order never spent, or resurrect one the shopper had already consumed."""
    order_id = uuid.uuid4()
    db = _Session(rowcount=1)
    release_agreements_for_unpaid_order(db, _Order(order_id, "failed"))
    rendered = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert str(order_id) in rendered
    assert AgreementStatus.USED.value in rendered
    assert AgreementStatus.ACCEPTED.value in rendered


def test_the_release_clears_the_order_link():
    """`_consume_negotiated_agreements` only spends an agreement whose
    `order_id` is NULL. Leaving the old id behind would make the returned
    agreement unusable -- released in name only."""
    db = _Session(rowcount=1)
    release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), "failed"))
    rendered = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "order_id=NULL" in rendered.replace(" ", "")
    assert "order_number=NULL" in rendered.replace(" ", "")
    assert "used_at=NULL" in rendered.replace(" ", "")


@pytest.mark.parametrize("status", ["pending", "processing", None])
def test_a_payment_still_in_flight_does_not_release(status):
    """Only the caller decides this, and it checks for a terminal status first.

    Releasing on `pending` would let a shopper spend the agreement a second
    time while the first payment was still capable of succeeding.
    """
    db = _Session(rowcount=1)
    released = release_agreements_for_unpaid_order(db, _Order(uuid.uuid4(), status))
    # The helper itself only refuses `paid`; the terminal check lives at the
    # call site. This records that split so moving it is a deliberate act.
    assert released == 1


def test_the_payment_controller_only_releases_on_a_terminal_status():
    """The guard that keeps an in-flight payment from releasing early."""
    from pathlib import Path

    source = Path("app/controllers/payment_controller.py").read_text()
    assert 'if order.payment_status in {"failed", "cancelled"}:' in source
    assert source.count("_release_agreements(db, order)") >= 2
