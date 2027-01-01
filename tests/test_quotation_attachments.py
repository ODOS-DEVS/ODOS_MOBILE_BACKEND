"""Files on a quotation thread, and who may put them there.

A brief is words about work, and a provider pricing words is guessing. The
picture of the living room is the request; without somewhere to put it the
conversation left Odos for WhatsApp at exactly the moment a price was being
agreed.

Properties under test:

  * `actor_role` comes from who is asking, never from the request. A customer
    must not be able to file a document attributed to the provider.
  * A closed thread is a record. Nothing is added to it after a price is
    settled, because that would change the apparent basis of the agreement.
  * You may remove your own file, and only your own.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers.service_controller import (
    MAX_QUOTATION_ATTACHMENTS,
    add_quotation_attachments,
    delete_quotation_attachment,
)
from app.models.service import ServiceQuotation, ServiceQuotationAttachment
from app.models.user import UserRole


class FakeDb:
    def __init__(self, quotation=None, store=None, attachment=None):
        self.quotation = quotation
        self.store = store
        self.attachment = attachment
        self.added: list = []
        self.deleted: list = []
        self.commits = 0

    def get(self, model, _pk, **_options):
        if model is ServiceQuotation:
            return self.quotation
        if model is ServiceQuotationAttachment:
            return self.attachment
        return self.store

    def scalar(self, _stmt):
        # The admin branch of `_load_quotation_for` asks RBAC whether the
        # administrator holds `services.view` (SEC-001). No role rows here, so
        # the administrator is answered from their legacy band.
        return None

    def scalars(self, _stmt):
        # Nobody here has blocked anybody.
        return iter(())

    def add(self, obj):
        self.added.append(obj)

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, _obj):
        pass


CUSTOMER_ID = uuid.uuid4()
VENDOR_ID = uuid.uuid4()
STRANGER_ID = uuid.uuid4()


def make_quotation(**overrides) -> ServiceQuotation:
    quotation = ServiceQuotation(
        id=overrides.pop("id", uuid.uuid4()),
        reference="QTE-100001",
        service_id="svc_1",
        store_id="store_1",
        customer_user_id=overrides.pop("customer_user_id", CUSTOMER_ID),
        customer_brief="Paint my living room, two coats.",
    )
    quotation.status = overrides.pop("status", "requested")
    quotation.attachments = overrides.pop("attachments", [])
    for key, value in overrides.items():
        setattr(quotation, key, value)
    return quotation


def filler_attachment(owner_id=None) -> ServiceQuotationAttachment:
    """A real row, because `quotation.attachments` is an instrumented
    collection and will not take a bare object."""
    return ServiceQuotationAttachment(
        id=uuid.uuid4(),
        uploaded_by_user_id=owner_id or CUSTOMER_ID,
        actor_role="customer",
        file_url="https://cdn/odos/existing.jpg",
        file_kind="image",
    )


def make_store():
    return SimpleNamespace(id="store_1", vendor_user_id=VENDOR_ID)


def user(user_id, role=UserRole.CUSTOMER):
    return SimpleNamespace(id=user_id, role=role)


class FakeUpload:
    """Stands in for an UploadFile; the media pipeline is stubbed out."""

    def __init__(self, filename="job.jpg", content_type="image/jpeg"):
        self.filename = filename
        self.content_type = content_type


@pytest.fixture
def stub_upload(monkeypatch):
    """Replace the storage call. What is under test is who may attach and
    when, not Cloudinary."""

    calls = []

    async def fake_save(upload, *, folder):
        calls.append(folder)
        return (f"https://cdn/odos/{upload.filename}", "image", None)

    monkeypatch.setattr(
        "app.controllers.service_controller.save_chat_attachment_upload", fake_save
    )
    return calls


# --- who may attach --------------------------------------------------------


class TestAttribution:
    @pytest.mark.anyio
    async def test_a_customers_file_is_filed_as_the_customer(self, stub_upload):
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        created = await add_quotation_attachments(
            db, quotation.id, [FakeUpload()], user(CUSTOMER_ID)
        )

        assert len(created) == 1
        assert created[0].actor_role == "customer"

    @pytest.mark.anyio
    async def test_a_providers_file_is_filed_as_the_provider(self, stub_upload):
        """A sketch or a materials list answers a question paragraphs
        cannot, so the provider can attach too."""
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        created = await add_quotation_attachments(
            db, quotation.id, [FakeUpload()], user(VENDOR_ID)
        )

        assert created[0].actor_role == "provider"

    @pytest.mark.anyio
    async def test_a_stranger_cannot_see_the_thread_at_all(self, stub_upload):
        """404 rather than 403: confirming it exists leaks that this
        customer approached this provider."""
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(
                db, quotation.id, [FakeUpload()], user(STRANGER_ID)
            )
        assert caught.value.status_code == 404

    @pytest.mark.anyio
    async def test_an_administrator_cannot_post_as_a_party(self, stub_upload):
        """Support reads these threads to settle arguments. Filing into one
        would misattribute evidence to a side."""
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(
                db, quotation.id, [FakeUpload()], user(uuid.uuid4(), UserRole.ADMIN)
            )
        assert caught.value.status_code == 403

    @pytest.mark.anyio
    async def test_files_land_in_the_services_folder(self, stub_upload):
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())
        await add_quotation_attachments(
            db, quotation.id, [FakeUpload()], user(CUSTOMER_ID)
        )
        assert stub_upload == ["services/quotations"]


# --- when a thread is closed ----------------------------------------------


class TestClosedThreads:
    @pytest.mark.anyio
    @pytest.mark.parametrize("status", ["accepted", "declined", "expired", "withdrawn"])
    async def test_nothing_is_added_after_the_price_is_settled(
        self, stub_upload, status
    ):
        quotation = make_quotation(status=status)
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(
                db, quotation.id, [FakeUpload()], user(CUSTOMER_ID)
            )
        assert caught.value.status_code == 400
        assert "closed" in caught.value.detail

    @pytest.mark.anyio
    @pytest.mark.parametrize("status", ["requested", "sent"])
    async def test_an_open_thread_still_accepts_files(self, stub_upload, status):
        quotation = make_quotation(status=status)
        db = FakeDb(quotation=quotation, store=make_store())

        created = await add_quotation_attachments(
            db, quotation.id, [FakeUpload()], user(CUSTOMER_ID)
        )
        assert len(created) == 1


# --- limits ----------------------------------------------------------------


class TestLimits:
    @pytest.mark.anyio
    async def test_a_full_thread_is_refused(self, stub_upload):
        quotation = make_quotation(
            attachments=[filler_attachment() for _ in range(MAX_QUOTATION_ATTACHMENTS)]
        )
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(
                db, quotation.id, [FakeUpload()], user(CUSTOMER_ID)
            )
        assert caught.value.status_code == 400

    @pytest.mark.anyio
    async def test_an_overlong_batch_is_trimmed_to_what_fits(self, stub_upload):
        """Trimming beats refusing the whole batch: the first files are
        still the ones the customer meant to send."""
        quotation = make_quotation(
            attachments=[
                filler_attachment() for _ in range(MAX_QUOTATION_ATTACHMENTS - 2)
            ]
        )
        db = FakeDb(quotation=quotation, store=make_store())

        created = await add_quotation_attachments(
            db, quotation.id, [FakeUpload() for _ in range(5)], user(CUSTOMER_ID)
        )
        assert len(created) == 2

    @pytest.mark.anyio
    async def test_an_empty_request_says_so(self, stub_upload):
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(db, quotation.id, [], user(CUSTOMER_ID))
        assert caught.value.status_code == 400

    @pytest.mark.anyio
    async def test_voice_notes_are_declined(self, monkeypatch):
        """The shared pipeline accepts audio because chat wants it. A
        quotation is a written record an administrator may read later."""

        async def fake_save(upload, *, folder):
            return ("https://cdn/odos/note.m4a", "audio", None)

        monkeypatch.setattr(
            "app.controllers.service_controller.save_chat_attachment_upload", fake_save
        )
        quotation = make_quotation()
        db = FakeDb(quotation=quotation, store=make_store())

        with pytest.raises(HTTPException) as caught:
            await add_quotation_attachments(
                db, quotation.id, [FakeUpload("note.m4a", "audio/m4a")], user(CUSTOMER_ID)
            )
        assert caught.value.status_code == 400
        assert "Voice notes" in caught.value.detail


# --- removing --------------------------------------------------------------


class TestRemoving:
    def test_you_may_remove_your_own_file(self):
        quotation = make_quotation()
        attachment = ServiceQuotationAttachment(
            id=uuid.uuid4(),
            quotation_id=quotation.id,
            uploaded_by_user_id=CUSTOMER_ID,
            actor_role="customer",
            file_url="https://cdn/odos/job.jpg",
            file_kind="image",
        )
        db = FakeDb(quotation=quotation, store=make_store(), attachment=attachment)

        delete_quotation_attachment(db, quotation.id, attachment.id, user(CUSTOMER_ID))
        assert db.deleted == [attachment]

    def test_you_may_not_remove_the_other_sides_file(self):
        """A provider deleting the customer's photograph of the job is
        exactly what this prevents."""
        quotation = make_quotation()
        attachment = ServiceQuotationAttachment(
            id=uuid.uuid4(),
            quotation_id=quotation.id,
            uploaded_by_user_id=CUSTOMER_ID,
            actor_role="customer",
            file_url="https://cdn/odos/job.jpg",
            file_kind="image",
        )
        db = FakeDb(quotation=quotation, store=make_store(), attachment=attachment)

        with pytest.raises(HTTPException) as caught:
            delete_quotation_attachment(db, quotation.id, attachment.id, user(VENDOR_ID))
        assert caught.value.status_code == 403
        assert db.deleted == []

    def test_nothing_is_removed_once_the_thread_is_closed(self):
        quotation = make_quotation(status="accepted")
        attachment = ServiceQuotationAttachment(
            id=uuid.uuid4(),
            quotation_id=quotation.id,
            uploaded_by_user_id=CUSTOMER_ID,
            actor_role="customer",
            file_url="https://cdn/odos/job.jpg",
            file_kind="image",
        )
        db = FakeDb(quotation=quotation, store=make_store(), attachment=attachment)

        with pytest.raises(HTTPException) as caught:
            delete_quotation_attachment(db, quotation.id, attachment.id, user(CUSTOMER_ID))
        assert caught.value.status_code == 400

    def test_a_file_from_another_thread_is_not_found(self):
        """The id is checked against this quotation, so a valid attachment
        id cannot be used to reach into someone else's thread."""
        quotation = make_quotation()
        attachment = ServiceQuotationAttachment(
            id=uuid.uuid4(),
            quotation_id=uuid.uuid4(),
            uploaded_by_user_id=CUSTOMER_ID,
            actor_role="customer",
            file_url="https://cdn/odos/other.jpg",
            file_kind="image",
        )
        db = FakeDb(quotation=quotation, store=make_store(), attachment=attachment)

        with pytest.raises(HTTPException) as caught:
            delete_quotation_attachment(db, quotation.id, attachment.id, user(CUSTOMER_ID))
        assert caught.value.status_code == 404
