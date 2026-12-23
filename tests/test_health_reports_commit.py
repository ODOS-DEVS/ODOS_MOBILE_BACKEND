"""/api/health must say which code is running, and must not guess.

Before this existed, the only way to tell staging from production was to
compare the data each returned — which is how a staging API pointed at the
production database went unnoticed for ten minutes. "Which commit is live?"
is the first question during an incident and it had no answer.

Coolify injects SOURCE_COMMIT and COOLIFY_BRANCH into the running container.
Nothing else does: not a laptop, not CI, not another host. So the absent case
is the common one and has to read as "unknown" rather than as an empty string
that a reader could mistake for a real value.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.routes import health as health_module


def build_client(monkeypatch, *, commit: str, branch: str, **overrides) -> TestClient:
    base = {
        "database_url": "postgresql+psycopg://u:p@localhost:5432/db",
        "secret_key": "x" * 32,
        "jwt_algorithm": "HS256",
        "access_token_expire_minutes": 30,
    }
    monkeypatch.setattr(
        health_module,
        "settings",
        # `_env_file=None` so a developer's own .env cannot decide what the
        # payment fields say.
        Settings(
            _env_file=None,
            **base,
            source_commit=commit,
            coolify_branch=branch,
            **overrides,
        ),
    )
    app = FastAPI()
    app.include_router(health_module.router, prefix="/api")
    return TestClient(app)


def test_reports_the_short_commit_and_branch(monkeypatch):
    client = build_client(
        monkeypatch,
        commit="b01080f57bba4c947a9f68cc66554072e62a3522",
        branch="main",
    )
    body = client.get("/api/health").json()

    # Short, because this is read by a human in a terminal during an incident.
    assert body["commit"] == "b01080f"
    assert body["branch"] == "main"


def test_says_unknown_rather_than_empty_when_not_deployed_by_coolify(monkeypatch):
    client = build_client(monkeypatch, commit="", branch="")
    body = client.get("/api/health").json()

    # An empty string in a dashboard reads as "no commit"; "unknown" reads as
    # "nobody told me". Only the second is true.
    assert body["commit"] == "unknown"
    assert body["branch"] == "unknown"


def test_whitespace_only_values_are_not_mistaken_for_a_commit(monkeypatch):
    client = build_client(monkeypatch, commit="   ", branch="\t")
    body = client.get("/api/health").json()

    assert body["commit"] == "unknown"
    assert body["branch"] == "unknown"


def test_existing_fields_are_unchanged(monkeypatch):
    """Mobile and the healthcheck read these. Adding must not disturb them."""
    client = build_client(monkeypatch, commit="abc1234", branch="staging")
    body = client.get("/api/health").json()

    assert body["status"] == "ok"
    # Named rather than compared as a whole set: the guarantee is that these
    # keep working, not that the payload can never grow. An exact-set check
    # fails on every addition, which trains the next person to loosen it.
    assert {"status", "rate_limit", "cache", "commit", "branch"} <= set(body)


def test_payment_readiness_is_reported(monkeypatch):
    """Whether this box can take a payment at all.

    A tester pressing Pay on staging got "Card and mobile money payments are
    temporarily unavailable", which reads as an outage. It was an environment
    with no `KUTANAPAY_API_KEY`, and there was no way to find that out without
    a token and a booking.
    """
    client = build_client(monkeypatch, commit="abc1234", branch="staging")
    body = client.get("/api/health").json()

    assert body["payments"] in {"live", "test", "simulated", "unconfigured"}


def test_simulation_is_visible_when_it_is_on(monkeypatch):
    """The state a tester most needs to confirm.

    `PAYMENTS_SIMULATED` is how a box with no gateway becomes testable, and
    there was no way to tell from outside whether the variable had actually
    taken -- which matters on a host that has silently dropped a saved
    setting before.
    """
    client = build_client(
        monkeypatch,
        commit="abc1234",
        branch="staging",
        payments_simulated=True,
        kutanapay_api_key="",
    )
    assert client.get("/api/health").json()["payments"] == "simulated"


def test_a_real_gateway_still_outranks_simulation(monkeypatch):
    """A box that can charge someone reports that, whatever the flag says."""
    client = build_client(
        monkeypatch,
        commit="abc1234",
        branch="staging",
        payments_simulated=True,
        kutanapay_api_key="sk_test_123",
    )
    assert client.get("/api/health").json()["payments"] == "test"


def test_no_gateway_and_no_flag_reads_unconfigured(monkeypatch):
    client = build_client(
        monkeypatch, commit="abc1234", branch="staging", kutanapay_api_key=""
    )
    assert client.get("/api/health").json()["payments"] == "unconfigured"


def test_payment_readiness_never_leaks_the_credentials(monkeypatch):
    """A boolean-ish word, not the key or the gateway address."""
    client = build_client(monkeypatch, commit="abc1234", branch="staging")
    body = client.get("/api/health").json()

    blob = str(body).lower()
    assert "api_key" not in blob
    assert "kutanapay.com" not in blob
