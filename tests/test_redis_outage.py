"""Redis being down, or over its plan limit, must not slow the shop down."""

import time

import pytest

from app.core import redis_client
from app.core.config import settings


class FakeRedis:
    def __init__(self):
        self.pings = 0
        self.up = True

    def ping(self):
        self.pings += 1
        if not self.up:
            raise ConnectionError("gone")

    def close(self):
        pass


@pytest.fixture
def redis_on(monkeypatch):
    monkeypatch.setattr(settings, "redis_url", "redis://example.invalid:6379")
    monkeypatch.setattr(settings, "cache_enabled", True)
    redis_client.close_redis()
    yield monkeypatch
    redis_client.close_redis()


def test_an_outage_costs_one_attempt_not_one_per_request(redis_on):
    attempts = []

    def refuse():
        attempts.append(1)
        raise RuntimeError("This database has reached current plan limits")

    redis_on.setattr(redis_client, "_build_redis_client", refuse)
    started = time.monotonic()
    assert [redis_client.get_redis() for _ in range(50)] == [None] * 50
    assert len(attempts) == 1
    assert time.monotonic() - started < 0.4
    assert "plan limits" in redis_client.redis_last_error()


def test_it_comes_back_by_itself(redis_on):
    fake = FakeRedis()
    redis_on.setattr(redis_client, "_build_redis_client", lambda: 1 / 0)
    assert redis_client.get_redis() is None
    redis_on.setattr(redis_client, "_build_redis_client", lambda: fake)
    assert redis_client.get_redis() is None
    redis_on.setattr(redis_client, "_retry_at", 0.0)
    assert redis_client.get_redis() is fake
    assert redis_client.redis_last_error() is None


def test_a_working_connection_is_not_pinged_every_time(redis_on):
    fake = FakeRedis()
    redis_on.setattr(redis_client, "_build_redis_client", lambda: fake)
    assert all(redis_client.get_redis() is fake for _ in range(20))
    assert fake.pings == 0
    fake.up = False
    redis_on.setattr(redis_client, "_ping_at", 0.0)
    assert redis_client.get_redis() is None
    assert redis_client.get_redis() is None
    assert fake.pings == 1


def test_nobody_waits_while_someone_else_connects(redis_on):
    redis_on.setattr(redis_client, "_build_redis_client", lambda: pytest.fail("second attempt"))
    with redis_client._connecting:
        assert redis_client.get_redis() is None
