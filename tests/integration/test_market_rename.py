"""Renaming a market takes its shops along, and shops left behind are put right."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db

MIGRATION = Path(__file__).parents[2] / "alembic/versions/b8c9d0_shops_follow_their_market.py"


@pytest.fixture
def db():
    engine = create_engine(TEST_DATABASE_URL, future=True)
    with engine.connect() as connection:
        outer = connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()
    engine.dispose()


def _market(db: Session, slug: str, *shop_slugs: str | None):
    from app.models.catalog import Market, Store

    key = uuid.uuid4().hex[:8]
    market = Market(id=f"market-{key}", slug=f"{slug}-{key}", title=f"{slug} {key}", image_key="market")
    db.add(market)
    db.flush()
    shops = [
        Store(id=f"st_{key}_{index}", slug=f"shop-{key}-{index}", title="Shop", image_key="k.jpg",
              market_id=market.id, market_slug=held or market.slug, is_active=True)
        for index, held in enumerate(shop_slugs)
    ]
    db.add_all(shops)
    db.commit()
    return market, shops


def _rename(db: Session, market, slug: str):
    from app.controllers.admin.catalog import update_admin_market
    from app.models import User
    from app.schemas.admin import AdminMarketUpsert

    admin = User(full_name="Admin", email=f"{uuid.uuid4().hex}@example.com", role="admin")
    db.add(admin)
    db.commit()
    asyncio.run(update_admin_market(db, admin, market.id, AdminMarketUpsert(name=slug, slug=slug)))


def test_shops_are_found_under_the_new_name(db):
    from app.controllers.catalog_controller import list_stores

    market, shops = _market(db, "before", None, None)
    _, (other,) = _market(db, "elsewhere", None)
    untouched, old, new = other.market_slug, market.slug, f"after-{uuid.uuid4().hex[:8]}"

    _rename(db, market, new)

    assert {shop.id for shop in list_stores(db, market_slug=new)} == {shop.id for shop in shops}
    assert list_stores(db, market_slug=old) == []
    db.refresh(other)
    assert other.market_slug == untouched


def test_the_migration_puts_left_behind_shops_right(db, monkeypatch):
    market, (stale, right) = _market(db, "spintex-market", "spintex", None)
    spec = importlib.util.spec_from_file_location("shops_follow", MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    from sqlalchemy import text

    monkeypatch.setattr(migration, "op", type("Op", (), {"execute": staticmethod(lambda sql: db.execute(text(sql)))}))

    migration.upgrade()

    db.expire_all()
    assert (stale.market_slug, right.market_slug) == (market.slug, market.slug)
