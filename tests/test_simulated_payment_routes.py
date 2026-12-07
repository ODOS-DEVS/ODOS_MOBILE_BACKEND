"""The simulator endpoints must not exist on a box that can take real payments."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core import config as config_module


def client(monkeypatch, *, simulated: bool) -> TestClient:
    monkeypatch.setattr(
        type(config_module.settings),
        "payments_are_simulated",
        property(lambda _self: simulated),
    )
    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def test_checkout_page_is_absent_when_not_simulated(monkeypatch):
    response = client(monkeypatch, simulated=False).get("/api/payments/simulated/ref-123")
    assert response.status_code == 404


def test_settling_is_absent_when_not_simulated(monkeypatch):
    response = client(monkeypatch, simulated=False).post(
        "/api/payments/simulated/ref-123", data={"outcome": "success"}
    )
    assert response.status_code == 404


def test_page_is_served_when_simulated(monkeypatch):
    response = client(monkeypatch, simulated=True).get("/api/payments/simulated/ref-123")
    assert response.status_code == 200
    body = response.text
    # Whoever lands here must know immediately that no money is moving.
    assert "Simulated payment" in body
    assert "Staging" in body
    assert "ref-123" in body


def test_the_simulator_is_not_advertised_in_the_api_schema(monkeypatch):
    """Hidden from the docs: it is not part of the API anyone should build against."""
    schema = client(monkeypatch, simulated=True).get("/openapi.json").json()
    assert not [path for path in schema["paths"] if "simulated" in path]
