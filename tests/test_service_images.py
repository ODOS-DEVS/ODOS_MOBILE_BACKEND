"""Photographs of the work.

`ServiceImage` had a table, a read schema, and a 4:3 slot on the storefront
card waiting for it since the marketplace was built. Nothing ever created
one, so every listing rendered as a coloured initials block -- for a trade,
where seeing the work *is* the decision.

The upload itself is `save_image_uploads`, already proven by the product
path and stubbed here. What these cover is what this layer decides: that
adding appends rather than replaces, that the cap counts what is already
there, and that deleting a row takes its file with it.
The upload path is `async`, and this repo declares no async test plugin --
`pytest-asyncio` happened to be in one developer's virtualenv, which is how
six tests passed locally and failed in CI. `asyncio.run` drives the coroutine
directly and needs nothing installed, which is the right trade for six tests:
a test dependency should not be the thing that decides whether a suite runs.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers import service_controller as ctrl
from app.models.catalog import Store
from app.models.service import Service, ServiceImage


class FakeDb:
    def __init__(self, store: Store, service: Service):
        self.store = store
        self.service = service
        self.deleted: list = []

    def scalar(self, _stmt):
        return self.service

    def get(self, model, _pk):
        return self.store if model is Store else self.service

    def add(self, obj):
        if isinstance(obj, ServiceImage):
            self.service.images.append(obj)

    def add_all(self, rows):
        for row in rows:
            self.add(row)

    def delete(self, obj):
        self.deleted.append(obj)
        if obj in self.service.images:
            self.service.images.remove(obj)

    def commit(self):
        pass

    def refresh(self, _obj):
        pass


def _run(coro):
    """Drive a coroutine without a test plugin."""
    return asyncio.run(coro)


def make_store() -> Store:
    store = Store(
        id="store_1",
        slug="adom",
        title="Adom Electricals",
        image_key="k.jpg",
        vendor_user_id=uuid.uuid4(),
    )
    store.offerings = ["services"]
    return store


def make_service(store: Store, image_count: int = 0) -> Service:
    service = Service(
        id="svc_1",
        slug="rewiring",
        store_id=store.id,
        title="Rewiring",
        pricing_model="fixed",
        booking_type="request",
        payment_timing="upfront",
        base_price=120.0,
        currency="GHS",
        status="draft",
        buffer_minutes=0,
    )
    service.packages = []
    service.addons = []
    service.images = [
        ServiceImage(service_id=service.id, image_url=f"https://img/{n}.jpg", sort_order=n)
        for n in range(image_count)
    ]
    return service


def user_for(store: Store):
    return SimpleNamespace(id=store.vendor_user_id)


@pytest.fixture
def stub_upload(monkeypatch):
    """Stand in for the real uploader, recording what it was handed."""
    seen: dict = {}

    async def _save(uploads, *, folder):
        seen["count"] = len(uploads)
        seen["folder"] = folder
        return [f"https://cdn/{folder}/{n}.jpg" for n in range(len(uploads))]

    monkeypatch.setattr(ctrl, "save_image_uploads", _save)
    return seen


@pytest.fixture
def stub_remove(monkeypatch):
    removed: list[str] = []
    monkeypatch.setattr(ctrl, "remove_media_file", lambda url: removed.append(url))
    return removed


# --- adding ----------------------------------------------------------------


def test_photos_are_added_to_a_listing(stub_upload):
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    created = _run(ctrl.add_service_images(db, service.id, ["a", "b"], user_for(store)))

    assert len(created) == 2
    assert stub_upload["folder"] == "services/listings"
    assert [i.sort_order for i in created] == [0, 1]


def test_adding_appends_rather_than_replacing(stub_upload):
    """A provider adding one photo of this week's job must not lose the
    other nine."""
    store = make_store()
    service = make_service(store, image_count=3)
    db = FakeDb(store, service)

    _run(ctrl.add_service_images(db, service.id, ["c"], user_for(store)))

    assert len(service.images) == 4
    # Ordering continues from the end rather than colliding with existing rows.
    assert service.images[-1].sort_order == 3


def test_the_cap_counts_photos_already_there(stub_upload):
    """Eight on the listing plus five offered means three are taken, not
    five -- the limit is per listing, not per upload."""
    store = make_store()
    service = make_service(store, image_count=ctrl.MAX_SERVICE_IMAGES - 2)
    db = FakeDb(store, service)

    _run(ctrl.add_service_images(db, service.id, ["a", "b", "c", "d"], user_for(store)))

    assert stub_upload["count"] == 2
    assert len(service.images) == ctrl.MAX_SERVICE_IMAGES


def test_a_full_listing_says_so_instead_of_silently_dropping(stub_upload):
    store = make_store()
    service = make_service(store, image_count=ctrl.MAX_SERVICE_IMAGES)
    db = FakeDb(store, service)

    with pytest.raises(HTTPException) as caught:
        _run(ctrl.add_service_images(db, service.id, ["a"], user_for(store)))

    assert caught.value.status_code == 400
    assert "Remove one" in caught.value.detail


def test_an_empty_upload_is_refused(monkeypatch):
    async def _none(uploads, *, folder):
        return []

    monkeypatch.setattr(ctrl, "save_image_uploads", _none)
    store = make_store()
    service = make_service(store)

    with pytest.raises(HTTPException) as caught:
        _run(ctrl.add_service_images(FakeDb(store, service), service.id, [], user_for(store)))
    assert caught.value.status_code == 400


def test_another_vendor_cannot_add_photos_to_your_listing(stub_upload):
    store = make_store()
    service = make_service(store)

    with pytest.raises(HTTPException) as caught:
        _run(
            ctrl.add_service_images(
                FakeDb(store, service), service.id, ["a"], SimpleNamespace(id=uuid.uuid4())
            )
        )
    assert caught.value.status_code == 404


# --- removing --------------------------------------------------------------


def test_deleting_a_photo_removes_the_file_behind_it(stub_remove):
    """Nothing references an image the way a booking references a package,
    so there is no record to keep readable -- and an orphaned file is how
    storage bills grow unnoticed."""
    store = make_store()
    service = make_service(store, image_count=2)
    db = FakeDb(store, service)
    target = service.images[0]

    ctrl.delete_service_image(db, service.id, target.id, user_for(store))

    assert target in db.deleted
    assert target.image_url in stub_remove
    assert len(service.images) == 1


def test_deleting_a_photo_that_is_not_there():
    store = make_store()
    service = make_service(store, image_count=1)
    with pytest.raises(HTTPException) as caught:
        ctrl.delete_service_image(FakeDb(store, service), service.id, uuid.uuid4(), user_for(store))
    assert caught.value.status_code == 404


# --- listing ---------------------------------------------------------------


def test_photos_come_back_in_the_order_they_were_put_in():
    store = make_store()
    service = make_service(store, image_count=3)
    service.images.reverse()

    listed = ctrl.list_service_images(FakeDb(store, service), service.id, user_for(store))
    assert [i.sort_order for i in listed] == [0, 1, 2]
