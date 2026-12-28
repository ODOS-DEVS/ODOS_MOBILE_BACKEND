"""Creating the menu a provider sells from.

The pricing engine has understood packages and add-ons since it was written:
`_package_for` and `_price_addons` price them, `ServicePackageRead` returns
them, bookings carry a `package_id`. Nothing could create one. A trade sold
as a menu -- which in this market is most of them -- had a single
`base_price` and no way to say what it bought.

The decisions worth pinning here are the ones that are not obvious: slugs are
unique within a service rather than globally, and a package named on a
booking is deactivated instead of deleted.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers.service_controller import (
    _unique_child_slug,
    create_service_addon,
    create_service_package,
    delete_service_addon,
    delete_service_package,
    list_service_packages,
    update_service_package,
)
from app.models.catalog import Store
from app.models.service import Service, ServiceAddon, ServicePackage


class FakeDb:
    """Enough session for CRUD that never issues a real query.

    Two different statements reach `scalar`: `_owned_service` selects the
    service, and the delete path counts bookings. Answered by reading the
    statement rather than by counting calls, so a test stays correct however
    many lookups the code under test happens to make.
    """

    def __init__(self, store: Store, service: Service, *, in_use: int = 0):
        self.store = store
        self.service = service
        self.in_use = in_use
        self.added: list = []
        self.deleted: list = []

    def scalar(self, stmt):
        # `count(*)` rather than "count": Service itself has `review_count`
        # and `booking_count` columns, so a plain substring matched the
        # service lookup too.
        return self.in_use if "count(*)" in str(stmt) else self.service

    def get(self, model, _pk):
        return self.store if model is Store else self.service

    def add(self, obj):
        self.added.append(obj)
        if isinstance(obj, ServicePackage):
            self.service.packages.append(obj)
        elif isinstance(obj, ServiceAddon):
            self.service.addons.append(obj)

    def delete(self, obj):
        self.deleted.append(obj)
        if obj in self.service.packages:
            self.service.packages.remove(obj)
        if obj in self.service.addons:
            self.service.addons.remove(obj)

    def commit(self):
        pass

    def refresh(self, _obj):
        pass


def make_store() -> Store:
    store = Store(
        id="store_1",
        slug="amas-braids",
        title="Ama's Braids",
        image_key="stores/ama.jpg",
        vendor_user_id=uuid.uuid4(),
    )
    store.offerings = ["services"]
    store.provider_verification = "verified"
    return store


def make_service(store: Store) -> Service:
    service = Service(
        id="svc_1",
        slug="knotless-braids",
        store_id=store.id,
        title="Knotless braids",
        pricing_model="package",
        booking_type="request",
        payment_timing="upfront",
        base_price=0.0,
        currency="GHS",
        status="draft",
        buffer_minutes=0,
    )
    service.packages = []
    service.addons = []
    return service


def package(**overrides):
    return SimpleNamespace(
        title=overrides.pop("title", "Knotless — medium"),
        description=overrides.pop("description", None),
        price=overrides.pop("price", 250.0),
        duration_minutes=overrides.pop("duration_minutes", 240),
        inclusions=overrides.pop("inclusions", ["Hair included", "Wash before braiding"]),
        min_quantity=overrides.pop("min_quantity", 1),
        is_active=overrides.pop("is_active", True),
        sort_order=overrides.pop("sort_order", 0),
    )


def addon(**overrides):
    return SimpleNamespace(
        title=overrides.pop("title", "Hair treatment"),
        description=overrides.pop("description", None),
        price=overrides.pop("price", 60.0),
        duration_minutes=overrides.pop("duration_minutes", 30),
        max_quantity=overrides.pop("max_quantity", 1),
        is_active=overrides.pop("is_active", True),
        sort_order=overrides.pop("sort_order", 0),
    )


def user_for(store: Store):
    return SimpleNamespace(id=store.vendor_user_id)


# --- creating --------------------------------------------------------------


def test_a_package_carries_what_it_includes():
    """`inclusions` is the difference between a price and an offer, and is
    what a customer actually reads."""
    store, service = make_store(), None
    service = make_service(store)
    db = FakeDb(store, service)

    created = create_service_package(db, service.id, package(), user_for(store))

    assert created.title == "Knotless — medium"
    assert created.price == 250.0
    assert created.inclusions == ["Hair included", "Wash before braiding"]
    assert created.min_quantity == 1


def test_a_package_can_require_a_minimum_order():
    """The caterer's floor: GH₵45 a plate, minimum fifty."""
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    created = create_service_package(
        db, service.id, package(title="Jollof and chicken", price=45.0, min_quantity=50),
        user_for(store),
    )
    assert created.min_quantity == 50


def test_packages_are_listed_in_the_order_the_provider_set():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    create_service_package(db, service.id, package(title="Wash", price=80, sort_order=2), user_for(store))
    create_service_package(db, service.id, package(title="Small", price=350, sort_order=1), user_for(store))

    titles = [p.title for p in list_service_packages(db, service.id, user_for(store))]
    assert titles == ["Small", "Wash"]


# --- slugs -----------------------------------------------------------------


def test_slugs_only_need_to_be_unique_within_one_service():
    """Two braiders may both offer "Wash and blow-dry", and should. These
    rows are scoped to a service, so only collisions inside it matter."""
    existing = [SimpleNamespace(slug="wash-and-blow-dry")]
    assert _unique_child_slug([], "Wash and blow-dry") == "wash-and-blow-dry"
    assert _unique_child_slug(existing, "Wash and blow-dry") == "wash-and-blow-dry-2"


def test_a_third_collision_keeps_counting():
    existing = [
        SimpleNamespace(slug="wash-and-blow-dry"),
        SimpleNamespace(slug="wash-and-blow-dry-2"),
    ]
    assert _unique_child_slug(existing, "Wash and blow-dry") == "wash-and-blow-dry-3"


# --- editing ---------------------------------------------------------------


def test_editing_a_package_replaces_its_inclusions():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)
    created = create_service_package(db, service.id, package(), user_for(store))

    updated = update_service_package(
        db, service.id, created.id,
        package(title="Knotless — medium", inclusions=["Hair included"]),
        user_for(store),
    )
    assert updated.inclusions == ["Hair included"]


def test_editing_a_package_that_is_not_on_this_service():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    with pytest.raises(HTTPException) as caught:
        update_service_package(db, service.id, uuid.uuid4(), package(), user_for(store))
    assert caught.value.status_code == 404


# --- deleting --------------------------------------------------------------


def test_an_unused_package_is_really_deleted():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service, in_use=0)
    created = create_service_package(db, service.id, package(), user_for(store))

    delete_service_package(db, service.id, created.id, user_for(store))

    assert created in db.deleted
    assert created not in service.packages


def test_a_package_a_booking_names_is_deactivated_not_deleted():
    """The failure this prevents: a past booking left describing work nobody
    can look up, because the provider tidied their menu."""
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service, in_use=3)
    created = create_service_package(db, service.id, package(), user_for(store))

    delete_service_package(db, service.id, created.id, user_for(store))

    assert created not in db.deleted
    assert created.is_active is False
    assert created in service.packages


def test_an_addon_a_booking_names_is_also_kept():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service, in_use=1)
    created = create_service_addon(db, service.id, addon(), user_for(store))

    delete_service_addon(db, service.id, created.id, user_for(store))

    assert created.is_active is False
    assert created not in db.deleted


def test_deleting_something_that_is_not_there():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)
    with pytest.raises(HTTPException) as caught:
        delete_service_addon(db, service.id, uuid.uuid4(), user_for(store))
    assert caught.value.status_code == 404


# --- ownership -------------------------------------------------------------


def test_another_vendor_cannot_add_to_your_menu():
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    with pytest.raises(HTTPException) as caught:
        create_service_package(db, service.id, package(), SimpleNamespace(id=uuid.uuid4()))

    # 404 rather than 403: whose service this is, is not a stranger's business.
    assert caught.value.status_code == 404


# --- add-ons ---------------------------------------------------------------


def test_an_addon_carries_its_own_time():
    """A treatment adds thirty minutes to the appointment, and the slot has
    to account for it."""
    store = make_store()
    service = make_service(store)
    db = FakeDb(store, service)

    created = create_service_addon(db, service.id, addon(), user_for(store))
    assert created.duration_minutes == 30
    assert created.max_quantity == 1
