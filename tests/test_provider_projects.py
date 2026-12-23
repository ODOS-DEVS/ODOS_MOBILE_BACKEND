"""Provider projects: past work on the service page, managed by the provider.

The properties held here:

  * the detail page shows **published** projects **with photographs**, this
    listing's first, then the provider's general ones, and never a project
    tied to another listing;
  * a provider manages only **their own** projects;
  * photographs carry a kind (gallery / before / after) and the card leads
    with the finished result.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from fastapi import HTTPException

from app.controllers import provider_projects as projects
from app.controllers.service_controller import get_public_service_detail
from app.models.catalog import Store
from app.models.service import ProviderProject, ProviderProjectImage, Service
from app.schemas.service import ProjectWrite, ServiceDetailRead


def _store(db, vendor, title="Adom Tiling"):
    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_prj_{suffix}",
        slug=f"prj-{suffix}",
        title=title,
        image_key="k.jpg",
        vendor_user_id=vendor.id,
        is_active=True,
    )
    store.offerings = ["services"]
    db.add(store)
    db.flush()
    return store


def _service(db, store, title):
    suffix = uuid.uuid4().hex[:10]
    service = Service(
        id=f"svc_prj_{suffix}",
        slug=f"svc-{suffix}",
        store_id=store.id,
        title=title,
        pricing_model="fixed",
        booking_type="request",
        payment_timing="upfront",
        base_price=300.0,
        currency="GHS",
        status="active",
        buffer_minutes=0,
    )
    db.add(service)
    db.flush()
    return service


def _project(db, store, title, *, service=None, published=True, kinds=("after",)):
    project = ProviderProject(
        store_id=store.id,
        service_id=service.id if service else None,
        title=title,
        is_published=published,
        completed_on=date(2026, 11, 2),
    )
    db.add(project)
    db.flush()
    for index, kind in enumerate(kinds):
        db.add(
            ProviderProjectImage(
                project_id=project.id,
                image_url=f"https://cdn.test/{title}-{kind}-{index}.jpg",
                kind=kind,
                sort_order=index,
            )
        )
    db.flush()
    db.expire(project)
    return project


@pytest.fixture
def setup(db, make_user):
    vendor = make_user("vendor")
    store = _store(db, vendor)
    bathrooms = _service(db, store, "Bathroom tiling")
    kitchens = _service(db, store, "Kitchen splashbacks")
    return vendor, store, bathrooms, kitchens


def test_detail_shows_this_listings_work_first_then_general_work(db, setup):
    _vendor, store, bathrooms, kitchens = setup
    _project(db, store, "general", kinds=("gallery",))
    _project(db, store, "bathroom", service=bathrooms, kinds=("before", "after"))
    _project(db, store, "kitchen", service=kitchens)
    _project(db, store, "hidden", service=bathrooms, published=False)
    _project(db, store, "no-photos", service=bathrooms, kinds=())

    detail = ServiceDetailRead.model_validate(get_public_service_detail(db, bathrooms.id))

    assert [p.title for p in detail.projects] == ["bathroom", "general"]
    bathroom = detail.projects[0]
    assert bathroom.cover_url.endswith("bathroom-after-1.jpg")
    assert [i.kind for i in bathroom.images] == ["before", "after"]


def test_detail_carries_the_provider_profile_for_the_hero(db, setup):
    _vendor, store, bathrooms, _ = setup
    store.image_banner_url = "https://cdn.test/cover.jpg"
    store.provider_bio = "Fifteen years of tiling across Accra."
    store.provider_credentials = ["City & Guilds tiling"]
    db.flush()

    detail = ServiceDetailRead.model_validate(get_public_service_detail(db, bathrooms.id))

    assert detail.provider.cover_url == "https://cdn.test/cover.jpg"
    assert detail.provider.bio.startswith("Fifteen years")
    assert detail.provider.credentials == ["City & Guilds tiling"]


def test_provider_creates_and_edits_own_project(db, setup):
    vendor, _store_row, bathrooms, _ = setup
    created = projects.create_project(
        db,
        vendor,
        ProjectWrite(
            title="  East Legon master bath  ",
            tags=["Tiling", "tiling", "Waterproofing"],
            service_id=bathrooms.id,
            duration_label="4 days",
        ),
    )
    assert created.title == "East Legon master bath"
    assert created.tags == ["Tiling", "Waterproofing"]

    updated = projects.update_project(
        db, vendor, str(created.id), ProjectWrite(title="Master bath", is_published=False)
    )
    assert updated.is_published is False
    assert updated.service_id is None
    assert [p.id for p in projects.list_my_projects(db, vendor)] == [created.id]


def test_provider_cannot_touch_another_providers_project(db, setup, make_user):
    _vendor, store, _bathrooms, _ = setup
    theirs = _project(db, store, "theirs")
    stranger = make_user("vendor")
    _store(db, stranger, title="Other Trade")

    with pytest.raises(HTTPException) as caught:
        projects.update_project(db, stranger, str(theirs.id), ProjectWrite(title="mine now"))
    assert caught.value.status_code == 404
    with pytest.raises(HTTPException):
        projects.delete_project(db, stranger, str(theirs.id))


def test_project_cannot_point_at_another_providers_listing(db, setup, make_user):
    _vendor, _store_row, bathrooms, _ = setup
    stranger = make_user("vendor")
    _store(db, stranger, title="Other Trade")

    with pytest.raises(HTTPException) as caught:
        projects.create_project(db, stranger, ProjectWrite(title="Borrowed", service_id=bathrooms.id))
    assert caught.value.status_code == 400


def test_delete_image_and_project_remove_files(db, setup, monkeypatch):
    vendor, store, _bathrooms, _ = setup
    project = _project(db, store, "tidy", kinds=("before", "after"))
    removed: list[str] = []
    monkeypatch.setattr(projects, "remove_media_file", removed.append)

    first = project.images[0]
    after = projects.delete_project_image(db, vendor, str(project.id), str(first.id))
    assert [i.kind for i in after.images] == ["after"]

    projects.delete_project(db, vendor, str(project.id))
    assert len(removed) == 2
    assert db.get(ProviderProject, project.id) is None


def test_detail_carries_the_providers_track_record_across_listings(db, setup):
    _vendor, store, bathrooms, kitchens = setup
    bathrooms.review_count = 3
    kitchens.review_count = 4
    db.flush()

    provider = ServiceDetailRead.model_validate(get_public_service_detail(db, bathrooms.id)).provider

    assert provider.review_count == 7
    assert provider.completed_jobs == 0
    assert provider.member_since is not None

