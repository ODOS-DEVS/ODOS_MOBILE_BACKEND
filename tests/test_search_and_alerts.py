"""One search across the site, "did you mean", saved searches and price alerts.

Pinned here:

* Suggestions group products, services, stores, categories and published
  resources; a draft or future-scheduled resource never appears.
* "Did you mean" corrects typos against what a shopper can see ("vouchr" ->
  "voucher", "earbud" -> "earbuds"), with pg_trgm and with the fallback, and
  stays quiet when the query found plenty.
* /me/saved-searches and /me/price-alerts are scoped to the caller: another
  shopper's ids answer 404, lists hold only one's own rows, signed out is 401.
* A price drop notifies once, through the in-app notification table; the same
  drop is not announced twice, a further drop waits out the cooldown, a rise
  says nothing. The edit hook does the same immediately after a commit.
* Saved searches announce new matches at most once a day.

Database-backed: runs against the migrated Postgres test database, inside a
rolled-back transaction per test (see conftest).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.models import NotificationEvent, PriceAlert, Product, Resource, SavedSearch
from app.models.catalog import Store
from app.schemas.resource import body_plain_text
from app.services import search_suggest_service as search
from app.services import shopper_alerts_service as alerts

BODY = [{"type": "paragraph", "text": "How to look after them."}]


@pytest.fixture
def client_as(db):
    from app.main import app

    def _client(user):
        def _current_user():
            if user is None:
                raise HTTPException(status_code=401, detail="Not authenticated")
            return user

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = _current_user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app, raise_server_exceptions=True)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def store(db, make_user):
    vendor = make_user("vendor")
    suffix = uuid.uuid4().hex[:10]
    row = Store(
        id=f"st_sa_{suffix}", slug=f"sa-{suffix}", title=f"Zqx Shop {suffix}",
        image_key="k.jpg", vendor_user_id=vendor.id,
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def make_product(db, store):
    def _make(title: str, price: float = 100.0, **extra) -> Product:
        product = Product(
            id=f"sa-product-{uuid.uuid4().hex[:12]}", title=title, price=price, image_key="k",
            stock=5, status="active", is_active=True, store_id=store.id,
            vendor_user_id=store.vendor_user_id, **extra,
        )
        db.add(product)
        db.flush()
        return product

    return _make


@pytest.fixture
def make_resource(db):
    def _make(title: str, **overrides) -> Resource:
        suffix = uuid.uuid4().hex[:10]
        values = {
            "slug": f"sa-{suffix}", "kind": "guide", "status": "published", "title": title,
            "summary": "A summary.", "body": BODY, "body_text": body_plain_text(BODY),
            "search_keywords": "", "tags": [], "audiences": ["everyone"],
            "published_at": datetime.now(UTC) - timedelta(hours=1), "related_ids": [],
            "cta_requires": "none",
        }
        values.update(overrides)
        resource = Resource(**values)
        db.add(resource)
        db.flush()
        return resource

    return _make


def _notices(db, user, kind):
    return db.scalars(
        select(NotificationEvent).where(NotificationEvent.user_id == user.id, NotificationEvent.kind == kind)
    ).all()


# --------------------------------------------------------------------------
# Search: suggestions and did-you-mean
# --------------------------------------------------------------------------


def test_suggest_groups_products_stores_and_published_resources_only(
    db, client_as, make_user, make_product, make_resource, store
):
    word = f"zqxlamp{uuid.uuid4().hex[:6]}"
    make_product(f"Brass {word} large")
    make_resource(f"Choosing a {word}")
    make_resource(f"Draft {word} notes", status="draft")
    make_resource(f"Scheduled {word} notes", published_at=datetime.now(UTC) + timedelta(days=2))

    body = client_as(make_user()).get("/api/search/suggest", params={"q": word}).json()

    assert [p["title"] for p in body["products"]] == [f"Brass {word} large"]
    assert [r["title"] for r in body["resources"]] == [f"Choosing a {word}"]
    assert body["resources"][0]["slug"].startswith("sa-")

    by_store = client_as(None).get("/api/search/suggest", params={"q": store.title}).json()
    assert [s["slug"] for s in by_store["stores"]] == [store.slug]


def test_suggest_include_limits_the_groups(db, client_as, make_product, make_resource):
    word = f"zqxmug{uuid.uuid4().hex[:6]}"
    make_product(f"{word} cup")
    make_resource(f"About {word}")
    body = client_as(None).get("/api/search/suggest", params={"q": word, "include": "resources"}).json()
    assert body["products"] == []
    assert len(body["resources"]) == 1
    # Products were not fetched, but they still count: two hits is "few", so a
    # correction may be offered, yet an exact word needs none.
    assert body["did_you_mean"] is None


@pytest.mark.parametrize("use_trgm", [True, False])
def test_did_you_mean_corrects_typos(db, make_product, use_trgm):
    if use_trgm and not search.trgm_available(db):
        pytest.skip("pg_trgm is not installed on the test database")
    make_product("Gift voucher for two")
    make_product("Wireless earbuds with case")

    assert search.did_you_mean_for(db, "vouchr", use_trgm=use_trgm) == "voucher"
    assert search.did_you_mean_for(db, "earbud", use_trgm=use_trgm) == "earbuds"
    assert search.did_you_mean_for(db, "wireless earbud", use_trgm=use_trgm) == "wireless earbuds"


def test_did_you_mean_leaves_known_words_alone(db, make_product):
    make_product("Wireless earbuds with case")
    assert search.did_you_mean_for(db, "earbuds") is None
    assert search.did_you_mean_for(db, "tv") is None  # too short to correct
    assert search.did_you_mean_for(db, "qqqqqqqqzz") is None  # nothing close


def test_suggest_offers_did_you_mean_only_when_few_results(db, client_as, make_product):
    make_product("Wireless earbuds with case")
    body = client_as(None).get("/api/search/suggest", params={"q": "earbud"}).json()
    assert body["did_you_mean"] == "earbuds"

    make_product("Gift voucher for two")
    body = client_as(None).get("/api/search/did-you-mean", params={"q": "vouchr"}).json()
    assert body == {"query": "vouchr", "did_you_mean": "voucher"}


def test_correct_words_is_pure():
    closest = {"vouchr": "voucher"}.get
    assert search.correct_words(["gift", "vouchr"], {"gift"}, closest) == "gift voucher"
    assert search.correct_words(["gift"], {"gift"}, closest) is None
    assert search.correct_words(["2024", "ab"], set(), closest) is None


# --------------------------------------------------------------------------
# Saved searches: CRUD and permissions
# --------------------------------------------------------------------------


def test_saved_search_crud_is_scoped_to_the_caller(db, client_as, make_user):
    alice, bob = make_user(), make_user()
    # Overrides are app-wide, so each call re-binds the caller before the request.
    def as_alice():
        return client_as(alice)

    def as_bob():
        return client_as(bob)

    created = as_alice().post(
        "/api/me/saved-searches",
        json={"query": "  Wireless   earbuds ", "filters": {"category": "electronics", "evil": "x", "max_price": "300"}},
    )
    assert created.status_code == 201
    saved = created.json()
    assert saved["query"] == "Wireless earbuds"
    assert saved["filters"] == {"category": "electronics", "max_price": "300"}
    assert saved["alerts_enabled"] is True

    again = as_alice().post(
        "/api/me/saved-searches",
        json={"query": "wireless earbuds", "filters": {"max_price": 300, "category": "electronics"}},
    )
    assert again.status_code == 200
    assert again.json()["id"] == saved["id"]

    assert [s["id"] for s in as_alice().get("/api/me/saved-searches").json()] == [saved["id"]]
    assert as_bob().get("/api/me/saved-searches").json() == []
    assert as_bob().patch(f"/api/me/saved-searches/{saved['id']}", json={"alerts_enabled": False}).status_code == 404
    assert as_bob().delete(f"/api/me/saved-searches/{saved['id']}").status_code == 404

    patched = as_alice().patch(f"/api/me/saved-searches/{saved['id']}", json={"alerts_enabled": False, "name": "Buds"})
    assert patched.json()["alerts_enabled"] is False
    assert patched.json()["name"] == "Buds"

    assert as_alice().delete(f"/api/me/saved-searches/{saved['id']}").status_code == 204
    assert as_alice().get("/api/me/saved-searches").json() == []

    assert client_as(None).get("/api/me/saved-searches").status_code == 401
    assert as_alice().post("/api/me/saved-searches", json={"query": "  "}).status_code == 422


# --------------------------------------------------------------------------
# Price alerts
# --------------------------------------------------------------------------


def test_price_alert_endpoints_are_scoped_and_idempotent(db, client_as, make_user, make_product):
    alice, bob = make_user(), make_user()
    product = make_product("Leather sandals", price=120)

    assert client_as(alice).get(f"/api/me/price-alerts/{product.id}").json()["active"] is False
    first = client_as(alice).put(f"/api/me/price-alerts/{product.id}")
    assert first.status_code == 200
    assert first.json()["price_at_subscription"] == 120
    assert client_as(alice).put(f"/api/me/price-alerts/{product.id}").status_code == 200
    assert db.scalar(select(PriceAlert.id).where(PriceAlert.user_id == alice.id).limit(2)) is not None
    assert len(db.scalars(select(PriceAlert).where(PriceAlert.user_id == alice.id)).all()) == 1

    listed = client_as(alice).get("/api/me/price-alerts").json()
    assert [row["product_id"] for row in listed] == [product.id]
    assert listed[0]["product"]["available"] is True
    assert client_as(bob).get("/api/me/price-alerts").json() == []
    assert client_as(bob).get(f"/api/me/price-alerts/{product.id}").json()["active"] is False

    # Bob deleting "his" alert on the same product leaves Alice's in place.
    assert client_as(bob).delete(f"/api/me/price-alerts/{product.id}").status_code == 204
    assert client_as(alice).get(f"/api/me/price-alerts/{product.id}").json()["active"] is True

    assert client_as(alice).put("/api/me/price-alerts/no-such-product").status_code == 404
    assert client_as(None).put(f"/api/me/price-alerts/{product.id}").status_code == 401


def test_price_drop_notifies_once_and_dedupes(db, make_user, make_product):
    shopper = make_user()
    product = make_product("Kente stole", price=100)
    alerts.subscribe_price_alert(db, shopper, product.id)
    now = datetime.now(UTC)

    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now) == 0  # no change

    product.price = 80
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now) == 1
    notices = _notices(db, shopper, alerts.PRICE_DROP_KIND)
    assert len(notices) == 1
    assert notices[0].route_type == "product"
    assert notices[0].route_target_id == product.id
    assert "GH₵80.00" in notices[0].body and "GH₵100.00" in notices[0].body

    # The same drop is never announced twice.
    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now + timedelta(days=2)) == 0

    # A further drop waits out the cooldown, then is announced.
    product.price = 70
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now + timedelta(hours=1)) == 0
    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now + timedelta(hours=13)) == 1

    # A rise says nothing.
    product.price = 150
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[product.id], now=now + timedelta(days=3)) == 0
    assert len(_notices(db, shopper, alerts.PRICE_DROP_KIND)) == 2


def test_price_drop_ignores_hidden_products_and_inactive_alerts(db, make_user, make_product):
    shopper = make_user()
    product = make_product("Woven basket", price=100)
    alerts.subscribe_price_alert(db, shopper, product.id)
    product.price = 50
    product.stock = 0
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[product.id]) == 0

    product.stock = 3
    alert = alerts.get_price_alert(db, shopper, product.id)
    alert.is_active = False
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[product.id]) == 0


def test_price_drop_hook_after_commit(db, make_user, make_product):
    shopper = make_user()
    product = make_product("Shea butter jar", price=40)
    alerts.subscribe_price_alert(db, shopper, product.id)

    product.price = 30
    db.commit()
    alerts.notify_price_drop(db, product.id)
    assert len(_notices(db, shopper, alerts.PRICE_DROP_KIND)) == 1
    alerts.notify_price_drop(db, product.id)
    assert len(_notices(db, shopper, alerts.PRICE_DROP_KIND)) == 1


def test_price_drop_per_shopper_daily_cap(db, make_user, make_product, monkeypatch):
    monkeypatch.setattr(alerts, "PRICE_ALERTS_PER_USER_PER_DAY", 2)
    shopper = make_user()
    products = [make_product(f"Bead set {i}", price=100) for i in range(3)]
    for product in products:
        alerts.subscribe_price_alert(db, shopper, product.id)
        product.price = 60
    db.flush()
    assert alerts.process_price_alerts(db, product_ids=[p.id for p in products]) == 2


# --------------------------------------------------------------------------
# Saved-search digest
# --------------------------------------------------------------------------


def test_saved_search_digest_at_most_once_a_day(db, make_user, make_product):
    shopper = make_user()
    word = f"zqxdrum{uuid.uuid4().hex[:6]}"
    saved, created = alerts.create_saved_search(db, shopper, query=word)
    assert created
    start = datetime.now(UTC)
    saved.last_checked_at = start - timedelta(hours=2)
    db.flush()

    assert alerts.process_saved_search_alerts(db, now=start) == 0  # nothing new yet

    saved.last_checked_at = start - timedelta(hours=2)
    make_product(f"Talking {word}", created_at=start - timedelta(hours=1))
    make_product("Unrelated chair", created_at=start - timedelta(hours=1))
    db.flush()
    assert alerts.process_saved_search_alerts(db, now=start) == 1
    notices = _notices(db, shopper, alerts.SAVED_SEARCH_KIND)
    assert len(notices) == 1
    assert notices[0].route_type == "saved_search"
    assert notices[0].route_target_id == str(saved.id)
    assert f"Talking {word}" in notices[0].body

    # A newer match the same day waits for tomorrow.
    make_product(f"Small {word}", created_at=start + timedelta(hours=1))
    db.flush()
    assert alerts.process_saved_search_alerts(db, now=start + timedelta(hours=2)) == 0
    assert alerts.process_saved_search_alerts(db, now=start + timedelta(hours=25)) == 1
    # Nothing new since: no notice.
    assert alerts.process_saved_search_alerts(db, now=start + timedelta(hours=50)) == 0


def test_saved_search_with_alerts_off_is_silent(db, make_user, make_product):
    shopper = make_user()
    word = f"zqxbowl{uuid.uuid4().hex[:6]}"
    saved, _ = alerts.create_saved_search(db, shopper, query=word, alerts_enabled=False)
    start = datetime.now(UTC)
    saved.last_checked_at = start - timedelta(hours=2)
    make_product(f"Clay {word}", created_at=start - timedelta(hours=1))
    db.flush()
    assert alerts.process_saved_search_alerts(db, now=start) == 0


def test_saved_search_filters_apply(db, make_user, make_product):
    shopper = make_user()
    word = f"zqxpot{uuid.uuid4().hex[:6]}"
    saved, _ = alerts.create_saved_search(db, shopper, query=word, filters={"max_price": "50"})
    start = datetime.now(UTC)
    saved.last_checked_at = start - timedelta(hours=2)
    make_product(f"Big {word}", price=90, created_at=start - timedelta(hours=1))
    db.flush()
    assert alerts.new_product_matches(db, saved, saved.last_checked_at) == []
    make_product(f"Small {word}", price=40, created_at=start - timedelta(hours=1))
    db.flush()
    assert [p.title for p in alerts.new_product_matches(db, saved, saved.last_checked_at)] == [f"Small {word}"]


def test_clean_filters_and_key_are_stable():
    assert alerts.clean_filters("products", {"max_price": "300.0", "x": "y", "store": " "}) == {"max_price": "300"}
    a = alerts.saved_search_key("products", "Earbuds ", {"category": "a"})
    b = alerts.saved_search_key("products", "earbuds", {"category": "a"})
    assert a == b
    assert a != alerts.saved_search_key("services", "earbuds", {"category": "a"})


def test_scheduler_wiring():
    import inspect

    import app.tasks as tasks
    from app.core.celery_app import celery_app

    assert "shopper-alerts" in celery_app.conf.beat_schedule
    assert hasattr(tasks, "shopper_alerts")
    main_src = inspect.getsource(__import__("app.main", fromlist=["x"]))
    assert "asyncio.create_task(_shopper_alerts_loop())" in main_src


def test_models_registered():
    assert SavedSearch.__tablename__ == "saved_searches"
    assert PriceAlert.__tablename__ == "price_alerts"
