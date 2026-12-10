"""Simulated payments must be impossible wherever a real payment is possible.

The flag alone does not enable them. `payments_are_simulated` also requires that
KutanaPay could not charge anyone: not live, and no API key. The two states are
mutually exclusive by construction rather than by remembering to unset a variable
before a production deploy.

These are the tests that matter most in this change. Everything else it does is
confined to staging; this is what keeps it there.
"""

from __future__ import annotations

import pytest

from app.core.config import Settings

BASE = dict(
    database_url="postgresql+psycopg://u:p@localhost:5432/d",
    secret_key="x" * 32,
    jwt_algorithm="HS256",
    access_token_expire_minutes=30,
)


def settings(**overrides) -> Settings:
    # Explicit empties: a developer's .env would otherwise supply real credentials
    # and the test would pass for the wrong reason.
    return Settings(**BASE, **{"kutanapay_api_key": "", "kutanapay_live": False, **overrides})


def test_off_unless_asked_for():
    assert settings().payments_are_simulated is False


def test_on_where_no_gateway_exists():
    """Staging: the flag set, and nothing configured that could take money."""
    assert settings(payments_simulated=True).payments_are_simulated is True


def test_a_configured_key_overrules_the_flag():
    """The flag set on a box holding a real key does nothing."""
    assert settings(payments_simulated=True, kutanapay_api_key="sk-real").payments_are_simulated is False


def test_live_mode_overrules_the_flag():
    assert settings(payments_simulated=True, kutanapay_live=True).payments_are_simulated is False


def test_production_shape_can_never_simulate():
    """A live key and live mode: the exact production configuration."""
    assert (
        settings(payments_simulated=True, kutanapay_api_key="sk-real", kutanapay_live=True).payments_are_simulated
        is False
    )


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_whitespace_is_not_a_key(blank):
    """A key of spaces cannot take a payment, so it must not block simulation either."""
    assert settings(payments_simulated=True, kutanapay_api_key=blank).payments_are_simulated is True


class TestGatewayGuard:
    """The guard that refuses checkout when no gateway is configured.

    Simulation exists *because* no gateway is configured, so the guard has to stand
    aside for it — but only for it. It blocked every simulated checkout on first
    deploy with "Card and mobile money payments are temporarily unavailable", which
    is what this covers.
    """

    def _guard(self, monkeypatch, *, simulated: bool):
        from app.controllers import payment_controller
        from app.core import config as config_module

        monkeypatch.setattr(
            type(config_module.settings),
            "payments_are_simulated",
            property(lambda _self: simulated),
        )
        return payment_controller._ensure_gateway_available

    def test_stands_aside_under_simulation(self, monkeypatch):
        self._guard(monkeypatch, simulated=True)()  # must not raise

    def test_still_refuses_when_not_simulating_and_unconfigured(self, monkeypatch):
        from fastapi import HTTPException

        from app.core import config as config_module

        guard = self._guard(monkeypatch, simulated=False)
        monkeypatch.setattr(config_module.settings, "kutanapay_api_key", "", raising=False)

        with pytest.raises(HTTPException) as raised:
            guard()
        assert raised.value.status_code == 503
