"""Payment and the ladder are decided in one place, for everyone.

Three routes wrote a fulfilment stage: the vendor endpoint with its own private
ladder and no payment check, the courier pickup straight over whatever the package
was, and the admin screen with whatever it was handed.

So a package could reach "out for delivery" having never been confirmed — and the
customer's progress bar then drew Confirmed and Preparing as done, because it
inferred them from the stage it landed on. One customer saw "Checking your payment"
above "Out for delivery" on the same screen.

order_state_service already decided all of this correctly and almost nobody called
it. These tests pin the rules at that one authority.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.order_state_service import can_advance_fulfilment


def _order(**kw):
    return SimpleNamespace(
        **{
            "status": "processing",
            "payment_status": "paid",
            "vendor_status": "pending",
            "cancellation_status": "none",
            **kw,
        }
    )


class TestPaymentComesFirst:
    def test_an_unpaid_order_cannot_be_confirmed(self):
        decision = can_advance_fulfilment(_order(payment_status="pending"), "confirmed")
        assert not decision
        assert "payment" in (decision.reason or "").lower()

    def test_an_unpaid_order_cannot_be_dispatched(self):
        order = _order(payment_status="pending", vendor_status="ready")
        assert not can_advance_fulfilment(order, "out_for_delivery")

    def test_a_failed_payment_cannot_be_fulfilled(self):
        assert not can_advance_fulfilment(_order(payment_status="failed"), "confirmed")

    def test_a_paid_order_may_proceed(self):
        assert can_advance_fulfilment(_order(payment_status="paid"), "confirmed")

    def test_standing_down_is_always_allowed(self):
        """A vendor must be able to cancel, or an unpaid order strands forever."""
        assert can_advance_fulfilment(_order(payment_status="failed"), "cancelled")


class TestOneStageAtATime:
    def test_a_stage_cannot_be_skipped(self):
        decision = can_advance_fulfilment(_order(vendor_status="pending"), "out_for_delivery")
        assert not decision
        assert "one stage at a time" in (decision.reason or "")

    def test_the_next_stage_is_allowed(self):
        assert can_advance_fulfilment(_order(vendor_status="ready"), "out_for_delivery")

    def test_it_cannot_go_backwards(self):
        assert not can_advance_fulfilment(_order(vendor_status="ready"), "confirmed")

    def test_restating_the_current_stage_is_harmless(self):
        assert can_advance_fulfilment(_order(vendor_status="ready"), "ready")


class TestPerPackageStage:
    """Fulfilment happens on a package; these rules read the order.

    A multi-vendor order is several packages at several stages, and the order's
    single column cannot describe them — so the caller passes the stage of the
    package it is moving.
    """

    def test_the_packages_stage_is_used_when_given(self):
        # Order says pending; this vendor's own package is ready.
        order = _order(vendor_status="pending")
        assert can_advance_fulfilment(order, "out_for_delivery", current_stage="ready")

    def test_the_packages_stage_can_also_refuse(self):
        order = _order(vendor_status="ready")
        assert not can_advance_fulfilment(order, "out_for_delivery", current_stage="pending")

    def test_it_falls_back_to_the_order_when_omitted(self):
        assert can_advance_fulfilment(_order(vendor_status="ready"), "out_for_delivery")


class TestOtherBlocks:
    def test_a_cancelled_order_cannot_be_fulfilled(self):
        assert not can_advance_fulfilment(_order(status="cancelled"), "confirmed")

    def test_a_pending_cancellation_pauses_fulfilment(self):
        order = _order(cancellation_status="requested")
        decision = can_advance_fulfilment(order, "confirmed")
        assert not decision
        assert "cancel" in (decision.reason or "").lower()
