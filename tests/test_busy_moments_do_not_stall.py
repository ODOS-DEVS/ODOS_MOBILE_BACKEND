"""Many requests at once wait their turn instead of stopping each other."""

from __future__ import annotations

import asyncio
import time
from typing import Annotated

import anyio.to_thread
import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from app.core import database
from app.core.database import get_db


def _signed_in(db: Annotated[Session, Depends(get_db)]) -> int:
    return db.execute(text("select 1")).scalar_one()


@pytest.fixture
def small_pool(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/busy.db",
        poolclass=QueuePool,
        pool_size=4,
        max_overflow=0,
        pool_timeout=3,
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(database.settings, "db_pool_size", 4)
    monkeypatch.setattr(database.settings, "db_max_overflow", 0)
    yield engine
    engine.dispose()


def _ask(app: FastAPI, times: int, threads: int) -> list[httpx.Response]:
    async def run():
        anyio.to_thread.current_default_thread_limiter().total_tokens = threads
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await asyncio.gather(*(client.get("/thing") for _ in range(times)))

    return asyncio.run(run())


def test_more_requests_than_threads_and_connections_all_finish(small_pool):
    app = FastAPI()

    @app.get("/thing")
    def thing(who: Annotated[int, Depends(_signed_in)], db: Annotated[Session, Depends(get_db)]):
        time.sleep(0.02)
        return db.execute(text("select 2")).scalar_one() + who

    started = time.monotonic()
    answers = _ask(app, times=40, threads=5)
    assert {answer.status_code for answer in answers} == {200}
    assert time.monotonic() - started < 3
    assert small_pool.pool.checkedout() == 0


def test_a_request_that_waited_too_long_is_told_to_try_again(small_pool, monkeypatch):
    monkeypatch.setattr(database.settings, "db_pool_timeout", 0.1)
    app = FastAPI()

    @app.get("/thing")
    def thing(who: Annotated[int, Depends(_signed_in)]):
        time.sleep(0.5)
        return who

    codes = sorted(answer.status_code for answer in _ask(app, times=6, threads=10))
    assert codes == [200, 200, 503, 503, 503, 503]


def test_a_failed_request_gives_its_place_back(small_pool):
    app = FastAPI()

    @app.get("/thing")
    def thing(who: Annotated[int, Depends(_signed_in)]):
        raise RuntimeError("broken")

    assert {answer.status_code for answer in _ask(app, times=10, threads=5)} == {500}
    assert small_pool.pool.checkedout() == 0
