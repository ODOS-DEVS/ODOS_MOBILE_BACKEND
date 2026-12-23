"""Settling a booking payment, and never leaving the shopper on an error.

The staging retest found the simulated payment page answering
`{"detail":"Something went wrong on our end."}` while the booking was marked
paid anyway. The cause: the booking branch built a `PaymentVerificationRead`,
which requires an `OrderRead`, and a booking has no order -- so Pydantic
raised *after* the payment had settled and committed.

Two properties here. The response shape cannot reintroduce that, and a
simulated payment can be re-verified without reaching for a gateway that
does not exist on this box.
"""

from __future__ import annotations

import inspect

from app.controllers import booking_payment_controller as booking_ctrl
from app.controllers import payment_controller


class TestTheResponseShape:
    def test_a_booking_outcome_is_not_forced_into_an_order_schema(self):
        """`PaymentVerificationRead.order` is a required `OrderRead`.

        Constructing one for a booking is what raised, so the booking branch
        must not mention it.
        """
        source = inspect.getsource(payment_controller.simulated_payment_outcome)
        booking_branch = source.split("if transaction.booking_id is not None:")[1]
        booking_branch = booking_branch.split("return _reconcile_payment_transaction")[0]
        # Construction, not mention: the comment explaining why it is absent
        # names it, and that comment is worth keeping.
        assert "PaymentVerificationRead(" not in booking_branch, (
            "the booking branch builds an order schema again -- that is the bug"
        )

    def test_the_order_schema_still_rejects_a_missing_order(self):
        """The guard that caught it. If this ever becomes optional, the test
        above stops being the thing protecting us."""
        import pytest
        from pydantic import ValidationError

        from app.schemas.payment import PaymentVerificationRead

        with pytest.raises(ValidationError):
            PaymentVerificationRead(
                order=None,
                reference="r",
                payment_status="paid",
                provider_status="paid",
                message="ok",
            )

    def test_the_landing_states_the_outcome(self):
        """So the booking page can say "paid" or "didn't go through" on
        arrival rather than showing a spinner and then a surprise."""
        transaction = object()
        paid = payment_controller._booking_landing(
            "https://odos.test/payment/return?reference=r", transaction, paid=True
        )
        failed = payment_controller._booking_landing(
            "https://odos.test/payment/return?reference=r", transaction, paid=False
        )
        assert paid.endswith("&payment=paid")
        assert failed.endswith("&payment=failed")

    def test_a_missing_landing_stays_missing(self):
        assert payment_controller._booking_landing(None, object(), paid=True) is None


class TestReVerifyingASimulatedPayment:
    def test_it_does_not_call_the_gateway(self):
        """The return page verifies, and the order result page verifies to
        identify a stray booking reference. Both would have reached for
        KutanaPay credentials that a simulating box does not have."""
        source = inspect.getsource(booking_ctrl.verify_booking_payment)
        assert 'transaction.provider == "simulated"' in source
        simulated_branch = source.split('if transaction.provider == "simulated":')[1]
        simulated_branch = simulated_branch.split("payload = kutanapay_get_checkout")[0]
        assert "kutanapay_get_checkout" not in simulated_branch

    def test_both_settled_vocabularies_count_as_paid(self):
        """The order path writes "success" on a settled transaction and the
        booking path writes "paid". Reading only one reports a paid booking
        as failed."""
        source = inspect.getsource(booking_ctrl.verify_booking_payment)
        assert '"paid", "success"' in source or '"success", "paid"' in source
