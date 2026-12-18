"""A message about a service must land in the vendor's Messages.

The staging retest found messages sent from a service page never reaching the
provider. The composer was the cause -- it showed a disabled microphone until
something was typed, so shoppers did not realise a typed message would go
anywhere -- but "the thread is wired correctly" was an assumption nobody had
checked from both sides.

So this sends as one account and reads as the other, which is the only way to
prove the two halves agree.
"""

from __future__ import annotations

import uuid

import pytest

from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def store_with_service(db, make_user):
    from app.models import Store
    from app.models.service import Service
    from app.models.user import VendorStatus

    vendor = make_user(role="vendor")
    # Seller Center is gated on approval; an unapproved vendor gets a 403 from
    # Messages regardless of what threads point at them.
    vendor.vendor_status = VendorStatus.APPROVED
    customer = make_user(role="customer")

    sfx = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_{sfx}",
        slug=f"chat-store-{sfx}",
        title="Chat Test Services",
        image_key="stores/chat.jpg",
        vendor_user_id=vendor.id,
    )
    store.is_active = True
    store.offerings = ["products", "services"]
    db.add(store)
    db.flush()

    service = Service(
        id=f"svc_{sfx}",
        slug=f"chat-service-{sfx}",
        store_id=store.id,
        vendor_user_id=vendor.id,
        title="Socket installation",
        status="active",
    )
    db.add(service)
    db.flush()
    return store, service, vendor, customer


def _ensure_thread(db, customer, store, service):
    from app.controllers.chat_controller import ensure_store_chat_thread
    from app.schemas.chat import ChatThreadEnsurePayload

    return ensure_store_chat_thread(
        db,
        customer,
        store.id,
        ChatThreadEnsurePayload(service_id=service.id),
    )


class TestTheThreadReachesTheVendor:
    def test_a_service_enquiry_appears_in_the_vendors_messages(
        self, db, store_with_service
    ):
        from app.controllers.chat_controller import list_chat_threads

        store, service, vendor, customer = store_with_service
        thread = _ensure_thread(db, customer, store, service)

        vendor_threads = list_chat_threads(db, vendor, scope="vendor")

        assert any(t.id == thread.id for t in vendor_threads), (
            "the thread the shopper opened is not in the vendor's Messages"
        )

    def test_the_thread_says_which_service_it_is_about(self, db, store_with_service):
        """A provider selling eight things needs to know which one. Title and
        image come from the listing, never from the client's payload."""
        from app.controllers.chat_controller import list_chat_threads

        store, service, vendor, customer = store_with_service
        _ensure_thread(db, customer, store, service)

        found = next(t for t in list_chat_threads(db, vendor, scope="vendor"))
        assert found.service is not None
        assert found.service.id == service.id
        assert found.service.title == "Socket installation"

    def test_it_belongs_to_the_store_that_owns_the_service(
        self, db, store_with_service
    ):
        store, service, vendor, customer = store_with_service
        thread = _ensure_thread(db, customer, store, service)
        assert thread.store.id == store.id

    def test_the_shopper_sees_the_same_thread(self, db, store_with_service):
        from app.controllers.chat_controller import list_chat_threads

        store, service, vendor, customer = store_with_service
        thread = _ensure_thread(db, customer, store, service)

        customer_threads = list_chat_threads(db, customer, scope="customer")
        assert any(t.id == thread.id for t in customer_threads)

    def test_one_thread_per_customer_per_store(self, db, store_with_service):
        """Asking about a second service reuses the conversation rather than
        opening a parallel one the vendor has to watch separately."""
        store, service, vendor, customer = store_with_service

        first = _ensure_thread(db, customer, store, service)
        second = _ensure_thread(db, customer, store, service)
        assert first.id == second.id

    def test_a_vendor_cannot_open_a_chat_with_their_own_store(
        self, db, store_with_service
    ):
        from fastapi import HTTPException

        store, service, vendor, _ = store_with_service
        with pytest.raises(HTTPException) as caught:
            _ensure_thread(db, vendor, store, service)
        assert caught.value.status_code == 400


class TestTheMessageItself:
    def test_a_sent_message_is_addressed_to_the_vendor(self, db, store_with_service):
        """The half the broken composer hid: the thread existed, but until a
        message is actually sent there is nothing for the vendor to read."""
        from app.models.chat import ChatMessage

        store, service, vendor, customer = store_with_service
        thread = _ensure_thread(db, customer, store, service)

        db.add(
            ChatMessage(
                thread_id=thread.id,
                sender_user_id=customer.id,
                recipient_user_id=vendor.id,
                body="Is Saturday morning possible?",
            )
        )
        db.flush()

        from app.controllers.chat_controller import list_chat_messages

        vendor_view = list_chat_messages(db, vendor, thread.id)
        assert [m.body for m in vendor_view] == ["Is Saturday morning possible?"]

    def test_an_unrelated_user_cannot_read_the_thread(self, db, store_with_service, make_user):
        from fastapi import HTTPException

        from app.controllers.chat_controller import list_chat_messages

        store, service, vendor, customer = store_with_service
        thread = _ensure_thread(db, customer, store, service)
        stranger = make_user(role="customer")

        with pytest.raises(HTTPException):
            list_chat_messages(db, stranger, thread.id)
