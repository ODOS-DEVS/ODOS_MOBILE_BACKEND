"""Verify must ask the provider that actually took the money.

Each branch here exists because sending a reference to the wrong gateway reports a
completed payment as failed. The simulated branch was added after a staging payment
settled correctly and the customer was still told "Paystack is not configured on this
environment yet" — the reference had fallen through to Paystack because a new provider
was introduced without a branch here.

A provider with no branch falls through to Paystack. That is the trap; these pin it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.controllers import payment_controller


@pytest.fixture
def no_gateway_calls(monkeypatch):
    """Any real gateway call is a failure: none of these should reach one."""

    def explode(*_args, **_kwargs):
        raise AssertionError("verify reached a live gateway")

    monkeypatch.setattr(payment_controller, "verify_transaction", explode)
    monkeypatch.setattr(payment_controller, "_verify_kutanapay_payment", explode)


def _transaction(provider: str, status: str = "success"):
    return SimpleNamespace(
        provider=provider,
        status=status,
        order=SimpleNamespace(id="order-1"),
        reference="ref-1",
    )


def _verify(monkeypatch, transaction):
    monkeypatch.setattr(
        payment_controller,
        "_load_payment_transaction_for_user",
        lambda *_a, **_k: transaction,
    )
    captured = {}

    def fake_serialize(order, txn, *, provider_status, message):
        captured.update(provider_status=provider_status, message=message)
        return captured

    monkeypatch.setattr(payment_controller, "_serialize_payment_verification", fake_serialize)
    payment_controller.verify_checkout_session(
        db=None, current_user=SimpleNamespace(id="user-1"), reference="ref-1"
    )
    return captured


def test_a_settled_simulated_payment_reports_success(monkeypatch, no_gateway_calls):
    result = _verify(monkeypatch, _transaction("simulated", status="success"))
    assert result["provider_status"] == "success"
    assert "confirmed" in result["message"].lower()


def test_a_failed_simulated_payment_says_so(monkeypatch, no_gateway_calls):
    result = _verify(monkeypatch, _transaction("simulated", status="failed"))
    assert result["provider_status"] == "failed"
    assert "didn't go through" in result["message"]


def test_a_retired_ipay_payment_is_still_terminal(monkeypatch, no_gateway_calls):
    """The branch that was already here. Kept covered so the pattern is not lost."""
    result = _verify(monkeypatch, _transaction("ipay", status="success"))
    assert result["provider_status"] == "success"
    assert "no longer use" in result["message"]
