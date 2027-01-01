"""A customer waiting for ODOS is seen by the whole support desk.

Each support thread names one admin. The list showed an admin only their own, so
the dashboard said two people were waiting while the support page was empty for
everyone but the admin they happened to be given to.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers.chat_controller import (
    ensure_support_chat_thread,
    list_chat_messages,
    list_chat_threads,
    post_chat_message,
    update_support_thread_status,
)
from app.core.database import engine
from app.models import AdminPermissionOverride, ChatMessage, ChatThread, NotificationEvent, Store, User
from app.models.chat import ChatThreadType, SupportChatStatus
from app.schemas.chat import SupportChatStatusUpdate, SupportChatThreadEnsurePayload
from app.services.admin_rbac_seed import sync_permission_catalogue
from app.services.realtime_service import realtime_manager
from app.services.support_desk import count_waiting


@pytest.fixture
def db():
    with engine.connect() as connection:
        outer = connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


def _person(db, **extra):
    user = User(full_name="Desk Test", email=f"{uuid.uuid4().hex}@example.com", is_verified=True, **extra)
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def waiting(db):
    customer, assigned = _person(db), _person(db, role="admin", admin_permission="admin")
    store = Store(id=f"st_{uuid.uuid4().hex[:12]}", slug=uuid.uuid4().hex, title="Desk", image_key="k.jpg")
    db.add(store)
    db.flush()
    thread = ChatThread(
        customer_user_id=customer.id, vendor_user_id=assigned.id, store_id=store.id,
        thread_type=ChatThreadType.SUPPORT, support_status=SupportChatStatus.WAITING_ON_ADMIN,
        last_message_text="Is anyone there?", last_message_at=datetime.now(UTC),
    )
    db.add(thread)
    db.flush()
    db.add(
        ChatMessage(
            thread_id=thread.id, sender_user_id=customer.id, recipient_user_id=assigned.id, body="Is anyone there?"
        )
    )
    db.flush()
    return thread


def _listed(db, user, thread):
    return [t for t in list_chat_threads(db, user, scope="support") if str(t.id) == str(thread.id)]


def _admin(db, band="admin"):
    return _person(db, role="admin", admin_permission=band)


def _say(db, user, thread, body="Hello, this is ODOS."):
    return asyncio.run(
        post_chat_message(db, user, str(thread.id), body=body, attachment=None, attachment_duration_seconds=None)
    )


def _refused(call, *args, **kwargs):
    with pytest.raises(HTTPException) as refusal:
        call(*args, **kwargs)
    return refusal.value.status_code


@pytest.mark.parametrize("band", ["admin", "support", "super_admin"])
def test_another_admin_on_the_desk_sees_the_waiting_customer(db, waiting, band):
    found = _listed(db, _admin(db, band), waiting)
    assert len(found) == 1
    assert found[0].unread_count == 1


def test_an_admin_without_support_access_is_told_so(db, waiting):
    outsider = _admin(db, "inventory")
    assert _refused(list_chat_threads, db, outsider, scope="support") == 403
    assert _refused(list_chat_messages, db, outsider, str(waiting.id)) == 403


def test_an_admin_who_loses_the_role_loses_the_threads_they_had(db, waiting):
    assigned = db.get(User, waiting.vendor_user_id)
    assigned.admin_permission = "inventory"
    db.flush()
    assert _refused(list_chat_messages, db, assigned, str(waiting.id)) == 403
    assert _refused(_say, db, assigned, waiting) == 403


def test_another_customer_does_not_see_it(db, waiting):
    assert _listed(db, _person(db), waiting) == []


def test_the_dashboard_counts_exactly_what_the_desk_lists(db, waiting):
    looked = _person(db)
    before = count_waiting(db)
    ensure_support_chat_thread(db, looked, SupportChatThreadEnsurePayload(subject="Just looking"))
    listed = [t for t in list_chat_threads(db, _admin(db), scope="support") if t.support_status == "waiting_on_admin"]
    assert count_waiting(db) == before == len(listed)
    assert str(looked.id) not in {str(t.customer_user_id) for t in listed}


def test_answering_clears_it_for_the_whole_desk_and_tells_the_customer(db, waiting):
    first, second = _admin(db, "support"), _admin(db)
    before = count_waiting(db)
    _say(db, first, waiting)
    seen = _listed(db, second, waiting)[0]
    assert (seen.support_status, seen.unread_count) == ("waiting_on_customer", 0)
    assert str(seen.assigned_admin_user_id) == str(first.id)
    assert count_waiting(db) == before - 1
    told = db.scalars(select(NotificationEvent).where(NotificationEvent.user_id == waiting.customer_user_id)).all()
    assert [event.route_type for event in told] == ["support_chat"]


def test_writing_again_puts_it_back_in_the_queue(db, waiting):
    admin = _admin(db)
    _say(db, admin, waiting)
    update_support_thread_status(db, admin, str(waiting.id), SupportChatStatusUpdate(status="resolved"))
    _say(db, db.get(User, waiting.customer_user_id), waiting, "It happened again")
    found = _listed(db, _admin(db, "support"), waiting)[0]
    assert (found.support_status, found.unread_count, found.resolved_at) == ("waiting_on_admin", 1, None)


def test_someone_who_may_only_look_does_not_mark_it_read(db, waiting):
    looker = _admin(db)
    sync_permission_catalogue(db)
    db.add(AdminPermissionOverride(user_id=looker.id, permission_code="support.view", effect="grant"))
    db.flush()
    assert len(list_chat_messages(db, looker, str(waiting.id))) == 1
    assert _listed(db, looker, waiting)[0].unread_count == 1
    assert _refused(_say, db, looker, waiting) == 403
    list_chat_messages(db, _admin(db, "support"), str(waiting.id))
    assert _listed(db, looker, waiting)[0].unread_count == 0


def test_a_new_chat_goes_only_to_someone_who_can_answer(db):
    for _ in range(3):
        _admin(db, "inventory")
    able = _admin(db, "support")
    customer = _person(db)
    thread = ensure_support_chat_thread(db, customer, SupportChatThreadEnsurePayload())
    assert db.get(User, thread.vendor_user_id).admin_permission not in {"inventory"}
    assert able.id


def test_opening_the_chat_again_does_not_move_it(db, waiting):
    platform = ensure_support_chat_thread(db, _person(db), SupportChatThreadEnsurePayload())
    customer, holder = db.get(User, platform.customer_user_id), platform.vendor_user_id
    for _ in range(3):
        _admin(db, "support")
    assert ensure_support_chat_thread(db, customer, SupportChatThreadEnsurePayload()).vendor_user_id == holder


def test_live_updates_reach_every_admin_on_the_desk(db, waiting, monkeypatch):
    on_desk, outsider = _admin(db, "support"), _admin(db, "inventory")
    heard = set()
    monkeypatch.setattr(realtime_manager, "publish_user_event_sync", lambda uid, name, _: heard.add((uid, name)))
    monkeypatch.setattr(
        realtime_manager, "publish_many_user_event_sync", lambda ids, name, _: heard.update((i, name) for i in ids)
    )
    _say(db, db.get(User, waiting.customer_user_id), waiting, "Still here")
    assert {(str(on_desk.id), "chat.message.created"), (str(on_desk.id), "chat.thread.updated")} <= heard
    assert not any(uid == str(outsider.id) for uid, _ in heard)
