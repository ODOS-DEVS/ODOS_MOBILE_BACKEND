"""Simulating a booking payment, and never being able to in production.

Staging has no KutanaPay credentials, so the booking flow could not be taken
past the Pay button -- and a decline cannot be triggered on demand against a
real gateway anyway. The simulation that orders already had now covers
bookings too.

It substitutes exactly one sentence: what the gateway answered. The amount
check, the booking lock, the escrow hold and the wallet credit are the real
code, reached the real way, which is the only reason simulating is worth
anything.

The property that matters most here is the one about where it cannot happen.
"""

from __future__ import annotations

import pytest


def _settings(**overrides):
    """A Settings instance with these values, in isolation.

    Built directly rather than by reloading `app.core.config`: a reload
    replaces the module-level `settings` while every module that imported it
    keeps the old object, so the reload leaks into unrelated tests. That is
    exactly what it did -- two simulated-payment tests passed alone and failed
    in a full run.

    `_env_file=None` keeps a developer's own `.env` out of the answer.
    """
    from app.core.config import Settings

    base = {
        "database_url": "postgresql+psycopg://u@localhost/x",
        "secret_key": "test-secret",
        "jwt_algorithm": "HS256",
        "access_token_expire_minutes": 60,
    }
    return Settings(_env_file=None, **{**base, **overrides})


class TestWhereItCannotHappen:
    """Simulation and real collection are mutually exclusive by construction.

    Not by discipline, and not by remembering to unset a flag: each of these
    is enough on its own to refuse.
    """

    def test_a_live_gateway_refuses_it(self):
        s = _settings(
            payments_simulated=True, kutanapay_api_key="live_key", kutanapay_live=True
        )
        assert s.payments_are_simulated is False

    def test_any_real_key_refuses_it(self):
        """Even a test key. If the box can reach a gateway, use the gateway."""
        s = _settings(payments_simulated=True, kutanapay_api_key="sk_test_123")
        assert s.payments_are_simulated is False

    def test_the_flag_has_to_be_set(self):
        s = _settings(kutanapay_api_key="")
        assert s.payments_are_simulated is False

    def test_a_box_with_no_gateway_and_the_flag_may_simulate(self):
        s = _settings(payments_simulated=True, kutanapay_api_key="")
        assert s.payments_are_simulated is True


class TestTheSettlementIsTheRealOne:
    def test_a_booking_payment_is_settled_by_the_booking_path(self):
        """A booking holds money in escrow rather than fulfilling a basket.

        Sending one through the order reconciler would leave the hold unset
        and the provider uncredited, so `simulated_payment_outcome` splits on
        `booking_id` exactly as the real gateway's webhook does.
        """
        import inspect

        from app.controllers import payment_controller

        source = inspect.getsource(payment_controller.simulated_payment_outcome)
        assert "transaction.booking_id is not None" in source
        assert "settle_booking_payment" in source

    def test_settlement_is_shared_with_the_real_gateway(self):
        """`settle_booking_payment` is what `verify_booking_payment` calls
        once it has an answer, so the simulated path cannot drift from it."""
        import inspect

        from app.controllers import booking_payment_controller as ctrl

        source = inspect.getsource(ctrl.verify_booking_payment)
        assert "settle_booking_payment" in source

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [("success", "paid"), ("failed", "failed")],
    )
    def test_the_outcome_speaks_the_gateway_vocabulary(self, outcome, expected):
        """The booking path reads KutanaPay's words, not the form's."""
        payload_status = "paid" if outcome == "success" else "failed"
        assert payload_status == expected

        from app.services.kutanapay_service import normalize_status

        assert normalize_status(payload_status) == expected


class TestSwitchingToTheRealGateway:
    """Going from the simulator to KutanaPay test mode is adding a key.

    Nothing else: no code change, no flag to remember to unset, and no state
    in between where half the payments are fake. The precedence is what makes
    that true, so it is pinned here.
    """

    def test_a_test_key_takes_over_from_the_simulator(self):
        s = _settings(payments_simulated=True, kutanapay_api_key="sk_test_123")
        assert s.payments_are_simulated is False
        assert s.kutanapay_is_configured is True
        assert s.kutanapay_is_live is False, "a test key must not read as live"

    def test_the_flag_may_be_left_behind_safely(self):
        """Nobody has to remember to remove PAYMENTS_SIMULATED, which is the
        kind of cleanup that gets forgotten on exactly one box."""
        with_flag = _settings(payments_simulated=True, kutanapay_api_key="sk_test_123")
        without = _settings(payments_simulated=False, kutanapay_api_key="sk_test_123")
        assert with_flag.payments_are_simulated == without.payments_are_simulated

    def test_going_live_needs_its_own_deliberate_act(self):
        """A test key does not become a live one by being present. Live
        collection waits on KUTANAPAY_LIVE, set on purpose."""
        s = _settings(kutanapay_api_key="sk_test_123", kutanapay_live=False)
        assert s.kutanapay_is_live is False
        assert _settings(kutanapay_api_key="sk_live_1", kutanapay_live=True).kutanapay_is_live
