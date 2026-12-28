"""A5-R6 / UX-015: a retried create with the same Idempotency-Key returns the first record."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core import idempotency


class _FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, name, value, nx=False, ex=None):
        if nx and name in self.data:
            return False
        self.data[name] = value
        return True

    def get(self, name):
        return self.data.get(name)

    def delete(self, name):
        self.data.pop(name, None)


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(idempotency, "get_redis", lambda: fake)
    return fake


def test_first_request_creates_and_a_repeat_gets_the_same_record(redis):
    assert idempotency.claim("vendor-product", "u1", "k1") is None
    idempotency.remember("vendor-product", "u1", "k1", "prod-1")
    assert idempotency.claim("vendor-product", "u1", "k1") == "prod-1"


def test_a_repeat_while_the_first_is_saving_is_refused(redis):
    assert idempotency.claim("vendor-product", "u1", "k2") is None
    with pytest.raises(HTTPException) as caught:
        idempotency.claim("vendor-product", "u1", "k2")
    assert caught.value.status_code == 409


def test_a_failed_create_frees_the_key(redis):
    assert idempotency.claim("vendor-service", "u1", "k3") is None
    idempotency.release("vendor-service", "u1", "k3")
    assert idempotency.claim("vendor-service", "u1", "k3") is None


def test_keys_are_per_user_and_optional(redis):
    idempotency.claim("vendor-product", "u1", "k4")
    idempotency.remember("vendor-product", "u1", "k4", "prod-9")
    assert idempotency.claim("vendor-product", "u2", "k4") is None
    assert idempotency.claim("vendor-product", "u1", None) is None
    assert idempotency.claim("vendor-product", "u1", "  ") is None


def test_without_redis_the_header_is_ignored(monkeypatch):
    monkeypatch.setattr(idempotency, "get_redis", lambda: None)
    assert idempotency.claim("vendor-product", "u1", "k5") is None


def test_the_routes_use_it():
    import inspect

    from app.routes import services, vendor

    assert "idempotency.claim" in inspect.getsource(vendor.add_vendor_product)
    assert "idempotency.claim" in inspect.getsource(services.post_service)
