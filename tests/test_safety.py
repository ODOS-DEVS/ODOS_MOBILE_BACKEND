"""Reporting what people post, and blocking the people who post it."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.database import get_db
from app.core.security import create_access_token
from app.models import (
    ChatMessage,
    ChatThread,
    ChatThreadType,
    ContentReport,
    NotificationEvent,
    Product,
    Review,
    Store,
    SystemEventLog,
    User,
    UserBlock,
)
from app.models.user import VendorStatus
from app.services.account_deletion_service import delete_account
from tests import test_service_reviews_read as service_reviews
from tests.conftest import requires_db

pytestmark = requires_db

service = service_reviews.listing

BLOCKED_ME = "Messages can't be sent in this chat."
I_BLOCKED = "You blocked them. Unblock them to send a message."


@pytest.fixture
def api(db):
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)


def _as(user) -> dict:
    token = create_access_token(str(user.id), token_version=user.token_version or 0)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def people(db, make_user):
    shopper, owner, admin = make_user(), make_user(role="vendor"), make_user(role="admin")
    shopper.full_name = "Ama Serwaa Kufuor"
    owner.vendor_status = VendorStatus.APPROVED
    admin.admin_permission = "super_admin"
    key = uuid.uuid4().hex[:8]
    store = Store(
        id=f"store_{key}", slug=f"s-{key}", title="Osu Lamps", image_key="bag", vendor_user_id=owner.id
    )
    store.is_active = True
    db.add(store)
    db.flush()
    product = Product(
        id=f"p_{key}", title="Clay lamp", category="Home", image_key="bag",
        price=100, store_id=store.id, vendor_user_id=owner.id, status="active", is_active=True,
        is_negotiable=True, stock=5,
    )
    db.add(product)
    db.flush()
    return shopper, owner, admin, store, product


@pytest.fixture
def chat(api, people):
    shopper, _, _, store, _ = people
    made = api.post(f"/api/chat/threads/store/{store.id}", headers=_as(shopper), json={})
    assert made.status_code == 201
    return made.json()["id"]


def test_a_chat_is_only_about_what_the_shop_really_sells(api, people):
    shopper, _, _, store, product = people
    url = f"/api/chat/threads/store/{store.id}"
    made_up = api.post(url, headers=_as(shopper), json={"product_title": "ODOS refund", "product_image_url": "x"})
    assert made_up.json()["product"] is None
    real = api.post(url, headers=_as(shopper), json={"product_id": product.id, "product_title": "ODOS refund"})
    assert real.json()["product"]["title"] == "Clay lamp"


def test_only_your_own_notices_can_be_marked_read(db, api, people):
    shopper, owner, *_ = people
    mine, theirs = (
        NotificationEvent(user_id=user.id, kind="x", title="t", body="b", icon="i") for user in (shopper, owner)
    )
    db.add_all([mine, theirs])
    db.flush()
    keys = [str(mine.id).upper(), str(theirs.id), "junk", "x" * 400]
    answer = api.post("/api/notifications/read-state", headers=_as(shopper), json={"keys": keys})
    assert answer.json() == {"read_keys": [str(mine.id)], "unread_count": 0}


def _say(api, user, thread, body="Hello"):
    return api.post(f"/api/chat/threads/{thread}/messages", headers=_as(user), data={"body": body})


def _block(api, user, source_id, source="chat_thread"):
    return api.post("/api/safety/blocks", headers=_as(user), json={"source": source, "source_id": source_id})


def _report(api, user, target_type, target_id, reason="rude", **extra):
    return api.post(
        "/api/safety/reports",
        headers=_as(user),
        json={"target_type": target_type, "target_id": str(target_id), "reason": reason, **extra},
    )


def _thread(api, user, scope):
    return api.get(f"/api/chat/threads?scope={scope}", headers=_as(user)).json()[0]


def _add_review(db, make_order, author, product, rating=1.0) -> Review:
    review = Review(
        user_id=author.id, order_id=make_order(user=author).id, product_id=product.id,
        rating=rating, comment="This shop is run by thieves",
    )
    db.add(review)
    db.flush()
    return review


# --- Blocking ----------------------------------------------------------------


@pytest.mark.parametrize("who", ["shopper", "shop"])
def test_a_block_stops_both_sides_and_only_the_blocker_is_told(api, db, people, chat, who):
    shopper, owner, *_ = people
    blocker, other = (shopper, owner) if who == "shopper" else (owner, shopper)
    made = _block(api, blocker, chat)
    assert made.status_code == 201
    assert made.json()["name"] == ("Osu Lamps" if who == "shopper" else "Ama Serwaa Kufuor")
    before = db.scalar(select(func.count(NotificationEvent.id)))

    mine, theirs = _say(api, blocker, chat), _say(api, other, chat)
    assert (mine.status_code, mine.json()["detail"]) == (403, I_BLOCKED)
    assert (theirs.status_code, theirs.json()["detail"]) == (403, BLOCKED_ME)
    assert db.scalar(select(func.count(ChatMessage.id)).where(ChatMessage.thread_id == uuid.UUID(chat))) == 0
    assert db.scalar(select(func.count(NotificationEvent.id))) == before

    scopes = {shopper.id: "customer", owner.id: "vendor"}
    seen = _thread(api, blocker, scopes[blocker.id])
    assert (seen["can_message"], seen["my_block_id"]) == (False, made.json()["id"])
    seen = _thread(api, other, scopes[other.id])
    assert (seen["can_message"], seen["my_block_id"]) == (False, None)
    assert api.get("/api/safety/blocks", headers=_as(other)).json() == []

    # Nobody can lift someone else's block; the blocker can.
    url = f"/api/safety/blocks/{made.json()['id']}"
    assert api.delete(url, headers=_as(other)).status_code == 204
    assert _say(api, other, chat).status_code == 403
    assert api.delete(url, headers=_as(blocker)).status_code == 204
    assert _say(api, other, chat).status_code == 201


def test_when_both_blocked_one_unblocking_is_not_enough(api, people, chat):
    shopper, owner, *_ = people
    first = _block(api, shopper, chat).json()["id"]
    assert _block(api, shopper, chat).json()["id"] == first
    _block(api, owner, chat)
    api.delete(f"/api/safety/blocks/{first}", headers=_as(shopper))
    assert _say(api, shopper, chat).json()["detail"] == BLOCKED_ME


def test_an_old_chat_can_be_read_but_a_new_one_cannot_be_started(api, db, people, chat):
    shopper, owner, _, store, product = people
    _say(api, shopper, chat, "Is it in stock?")
    _block(api, shopper, chat)
    again = api.post(
        f"/api/chat/threads/store/{store.id}", headers=_as(shopper), json={"product_id": product.id}
    )
    assert again.json()["my_block_id"] and again.json()["product"] is None
    assert len(api.get(f"/api/chat/threads/{chat}/messages", headers=_as(shopper)).json()) == 1

    db.delete(db.get(ChatThread, uuid.UUID(chat)))
    db.commit()
    refused = api.post(f"/api/chat/threads/store/{store.id}", headers=_as(shopper), json={})
    assert refused.status_code == 403


def test_price_offers_are_stopped_too_but_an_open_one_can_be_closed(api, db, people, chat):
    shopper, owner, _, _, product = people
    offer = {"product_id": product.id, "unit_price": 80, "quantity": 1}
    deal = api.post("/api/negotiations", headers=_as(shopper), json=offer)
    assert deal.status_code == 201, deal.text
    url = f"/api/negotiations/{deal.json()['id']}"
    _block(api, shopper, chat)
    notices = db.scalar(select(func.count(NotificationEvent.id)))
    for path, body in (("counter", {"unit_price": 90}), ("accept", None)):
        assert api.post(f"{url}/{path}", headers=_as(owner), json=body).status_code == 403
    assert api.post(f"{url}/reject", headers=_as(owner), json={"message": "Go away"}).status_code == 200
    assert api.post("/api/negotiations", headers=_as(shopper), json=offer).status_code == 403
    assert db.scalar(select(func.count(NotificationEvent.id))) == notices


def test_support_chat_cannot_be_blocked_or_reported(api, db, people):
    shopper, *_ = people
    support = api.post("/api/chat/threads/support", headers=_as(shopper), json={}).json()["id"]
    assert _block(api, shopper, support).status_code == 400
    assert _report(api, shopper, "chat_thread", support).status_code == 400
    # Even if that admin was blocked as a person somewhere else.
    thread = db.get(ChatThread, uuid.UUID(support))
    assert thread.thread_type == ChatThreadType.SUPPORT
    db.add(UserBlock(blocker_user_id=shopper.id, blocked_user_id=thread.vendor_user_id, known_as="reviewer"))
    db.flush()
    assert _say(api, shopper, support).status_code == 201


def test_a_stranger_cannot_block_or_report_through_a_chat_they_are_not_in(api, make_user, people, chat):
    _say(api, people[0], chat)
    stranger = make_user()
    assert _block(api, stranger, chat).status_code == 404
    assert _report(api, stranger, "chat_thread", chat).status_code == 404


def test_a_blocked_reviewer_is_hidden_from_the_blocker_only(api, db, people, make_user, make_order):
    shopper, _, _, _, product = people
    reader = make_user()
    review = _add_review(db, make_order, shopper, product)
    url = f"/api/reviews/products/{product.id}"
    made = _block(api, reader, str(review.id), "review")
    assert made.json()["name"] == "Ama K.", "a review never gave the full name away"
    assert api.get(url, headers=_as(reader)).json() == []
    assert len(api.get(url).json()) == 1
    assert [row["name"] for row in api.get("/api/safety/blocks", headers=_as(reader)).json()] == ["Ama K."]
    assert _block(api, shopper, str(review.id), "review").status_code == 400


def test_service_reviews_follow_the_same_rules(api, db, make_user, service):
    author, reader, admin = make_user(), make_user(), make_user(role="admin")
    admin.admin_permission = "super_admin"
    review = service_reviews._review(db, service, author, rating=1, comment="Never came")
    service_reviews._review(db, service, make_user(), rating=5, comment="Good work")
    url = f"/api/services/{service.id}/reviews"
    _block(api, reader, str(review.id), "service_review")
    assert api.get(url, headers=_as(reader)).json()["total"] == 1
    assert api.get(url).json()["total"] == 2

    assert _report(api, reader, "service_review", review.id).status_code == 201
    report = api.get("/api/admin/reports", headers=_as(admin)).json()["items"][0]
    resolve = f"/api/admin/reports/{report['id']}/resolve"
    assert api.post(resolve, headers=_as(admin), json={"action": "hide"}).json()["status"] == "hidden"
    db.refresh(service)
    assert (service.rating, service.review_count) == (5, 1)
    assert api.post(resolve, headers=_as(admin), json={"action": "restore"}).status_code == 200
    db.refresh(service)
    assert (service.rating, service.review_count) == (3, 2)


def test_a_reported_service_can_be_taken_down(api, db, make_user, service):
    reader, admin = make_user(), make_user(role="admin")
    admin.admin_permission = "super_admin"
    service.status = "active"
    db.flush()
    assert _report(api, reader, "service", service.id, reason="misleading").status_code == 201
    report = api.get("/api/admin/reports", headers=_as(admin)).json()["items"][0]
    assert (report["target_type"], report["snapshot"]["title"]) == ("service", service.title)
    resolve = f"/api/admin/reports/{report['id']}/resolve"
    assert api.post(resolve, headers=_as(admin), json={"action": "hide"}).json()["status"] == "hidden"
    db.refresh(service)
    assert service.status == "rejected"
    assert "after a report" in service.rejection_reason
    assert _report(api, reader, "service", service.id).status_code == 404


# --- Reporting ---------------------------------------------------------------


def test_reporting_twice_is_fine_and_makes_one_report(api, db, people):
    shopper, *_, product = people
    for _ in range(2):
        sent = _report(api, shopper, "product", product.id, "scam", note="  Not real  ")
        assert (sent.status_code, sent.json()) == (201, {"message": "Thanks, we'll look at it."})
    report = db.scalars(select(ContentReport)).one()
    assert (report.note, report.snapshot["title"]) == ("Not real", "Clay lamp")


def test_what_can_not_be_reported(api, people):
    shopper, owner, _, store, product = people
    assert _report(api, owner, "store", store.id).status_code == 400
    assert _report(api, owner, "product", product.id).status_code == 400
    assert _report(api, shopper, "product", "nope").status_code == 404
    assert _report(api, shopper, "review", "not-a-uuid").status_code == 404
    assert _report(api, shopper, "store", store.id, "because").status_code == 422
    assert api.post("/api/safety/reports", json={}).status_code == 401


def test_deleting_the_message_does_not_delete_the_evidence(api, people, chat):
    shopper, owner, admin, *_ = people
    message = _say(api, owner, chat, "Send the money to my own number").json()["id"]
    assert _report(api, owner, "chat_message", message).status_code == 400
    _report(api, shopper, "chat_message", message, "scam")
    _report(api, shopper, "chat_thread", chat, "scam")
    api.delete(f"/api/chat/messages/{message}", headers=_as(owner))
    reports = api.get("/api/admin/reports", headers=_as(admin)).json()["items"]
    assert len(reports) == 2
    for report in reports:
        assert report["snapshot"]["messages"][0]["body"] == "Send the money to my own number"
        assert (report["reported_user_id"], report["store_name"]) == (str(owner.id), "Osu Lamps")


def test_hiding_a_review_answers_every_report_and_fixes_the_rating(
    api, db, people, make_user, make_order
):
    shopper, owner, admin, _, product = people
    review = _add_review(db, make_order, shopper, product)
    _add_review(db, make_order, make_user(), product, rating=5)
    for reporter in (owner, make_user()):
        _report(api, reporter, "review", review.id)
    reports = api.get("/api/admin/reports", headers=_as(admin)).json()["items"]
    assert [r["open_reports"] for r in reports] == [2, 2]
    url = f"/api/admin/reports/{reports[0]['id']}/resolve"
    assert api.post(url, headers=_as(admin), json={"action": "hide"}).json()["status"] == "hidden"
    assert api.get("/api/admin/reports/count", headers=_as(admin)).json() == {"open": 0}
    assert len(api.get("/api/admin/reports?view=closed", headers=_as(admin)).json()["items"]) == 2
    db.refresh(product)
    assert product.rating == 5
    assert api.post(url, headers=_as(admin), json={"action": "dismiss"}).status_code == 409
    logged = db.scalars(select(SystemEventLog).where(SystemEventLog.action == "report.hide")).one()
    assert (logged.actor_id, logged.entity_id) == (str(admin.id), reports[0]["id"])


def test_hiding_a_message_and_a_product(api, db, people, chat):
    shopper, owner, admin, store, product = people
    message = _say(api, owner, chat).json()["id"]
    _report(api, shopper, "chat_message", message)
    _report(api, shopper, "product", product.id)
    _report(api, shopper, "store", store.id)
    outcomes = {}
    for report in api.get("/api/admin/reports", headers=_as(admin)).json()["items"]:
        url = f"/api/admin/reports/{report['id']}/resolve"
        outcomes[report["target_type"]] = api.post(url, headers=_as(admin), json={"action": "hide"}).status_code
    assert outcomes == {"chat_message": 200, "product": 200, "store": 400}
    assert db.get(ChatMessage, uuid.UUID(message)) is None
    db.refresh(product)
    assert (product.status, product.hidden_by) == ("hidden", "admin")


def test_the_desk_follows_admin_permissions(api, db, people, monkeypatch):
    from app.services import admin_rbac

    shopper, _, _, _, product = people
    helper = User(full_name="Helper", email=f"{uuid.uuid4().hex}@example.com", role="admin")
    db.add(helper)
    db.flush()
    _report(api, shopper, "product", product.id)
    report = db.scalars(select(ContentReport)).one()
    url = f"/api/admin/reports/{report.id}/resolve"

    def tries(*codes):
        monkeypatch.setattr(admin_rbac, "effective_permissions", lambda *_: set(codes))
        return (
            api.get("/api/admin/reports", headers=_as(helper)).status_code,
            api.post(url, headers=_as(helper), json={"action": "hide"}).status_code,
        )

    assert api.get("/api/admin/reports", headers=_as(shopper)).status_code == 403
    assert tries() == (403, 403)
    assert tries("reviews.view") == (200, 403)
    assert tries("reviews.view", "reviews.moderate") == (200, 403), "products need their own permission"
    assert tries("reviews.moderate", "products.unpublish") == (200, 200)


# --- Leaving -----------------------------------------------------------------


def test_deleting_an_account_keeps_the_report_and_forgets_the_person(
    api, db, people, chat, make_user, make_order
):
    shopper, owner, admin, _, product = people
    review = _add_review(db, make_order, shopper, product)
    reader = make_user()
    _block(api, reader, str(review.id), "review")
    _block(api, shopper, chat)
    _report(api, owner, "review", review.id)
    _report(api, shopper, "product", product.id, note="My number is 0244 000 000")

    delete_account(db, shopper)

    blocks = db.scalars(select(UserBlock)).all()
    assert [block.blocker_user_id for block in blocks] == [reader.id]
    reports = api.get("/api/admin/reports", headers=_as(admin)).json()["items"]
    against = next(r for r in reports if r["target_type"] == "review")
    by_them = next(r for r in reports if r["target_type"] == "product")
    assert against["snapshot"]["body"] and against["reported_user_name"] == "Deleted user"
    assert (by_them["reporter_name"], by_them["note"]) == ("Deleted user", None)
    assert "Ama" not in str(reports)


def test_reports_and_blocks_are_rate_limited(monkeypatch, make_user):
    from app.core import rate_limit

    seen = []
    monkeypatch.setattr(rate_limit, "enforce_rate_limits_with_memory_fallback", seen.extend)
    user = make_user()
    rate_limit.limit_report(user)
    rate_limit.limit_block(user)
    assert {rule.identifier for rule in seen} == {str(user.id)} and len(seen) == 3
