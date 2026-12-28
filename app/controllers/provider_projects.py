"""Past work a service provider shows off: projects with before/after photos.

The public service page reads these through `published_projects_for`; the
provider manages them through the functions below, always scoped to the store
they own.
"""

from __future__ import annotations

import uuid

from sqlalchemy import case, select
from sqlalchemy.orm import Session, selectinload

from app.controllers.service_controller import (
    _bad_request,
    _not_found,
    _provider_store,
)
from app.models.service import ProviderProject, ProviderProjectImage, Service
from app.models.user import User
from app.services.media_service import remove_media_file, save_image_uploads

#: A portfolio, not an archive: enough to show range, few enough to load fast.
MAX_PROJECTS_PER_STORE = 40
MAX_IMAGES_PER_PROJECT = 16
#: How many a listing's page shows.
PUBLIC_PROJECT_LIMIT = 24
IMAGE_KINDS = ("gallery", "before", "after")


def published_projects_for(db: Session, service: Service) -> list[ProviderProject]:
    """Published projects with photographs: this listing's first, then general ones.

    A project tied to a different listing of the same provider is left out,
    so a cleaner's office jobs do not appear under their carpet service.
    """
    stmt = (
        select(ProviderProject)
        .where(
            ProviderProject.store_id == service.store_id,
            ProviderProject.is_published.is_(True),
            (ProviderProject.service_id == service.id) | (ProviderProject.service_id.is_(None)),
        )
        .options(selectinload(ProviderProject.images))
        .order_by(
            case((ProviderProject.service_id == service.id, 0), else_=1),
            ProviderProject.sort_order,
            ProviderProject.completed_on.desc().nulls_last(),
            ProviderProject.created_at.desc(),
        )
        .limit(PUBLIC_PROJECT_LIMIT)
    )
    return [project for project in db.scalars(stmt) if project.images]


def _owned_project(db: Session, user: User, project_id: str) -> ProviderProject:
    store = _provider_store(db, user)
    try:
        key = uuid.UUID(str(project_id))
    except ValueError as exc:
        raise _not_found("Project not found.") from exc
    project = db.scalar(
        select(ProviderProject)
        .where(ProviderProject.id == key, ProviderProject.store_id == store.id)
        .options(selectinload(ProviderProject.images))
    )
    if project is None:
        raise _not_found("Project not found.")
    return project


def _check_service(db: Session, store_id: str, service_id: str | None) -> None:
    if service_id is None:
        return
    service = db.get(Service, service_id)
    if service is None or service.store_id != store_id:
        raise _bad_request("That service isn't one of yours.")


def list_my_projects(db: Session, user: User) -> list[ProviderProject]:
    store = _provider_store(db, user)
    return list(
        db.scalars(
            select(ProviderProject)
            .where(ProviderProject.store_id == store.id)
            .options(selectinload(ProviderProject.images))
            .order_by(ProviderProject.sort_order, ProviderProject.created_at.desc())
        )
    )


def create_project(db: Session, user: User, payload) -> ProviderProject:
    store = _provider_store(db, user)
    count = len(list(db.scalars(select(ProviderProject.id).where(ProviderProject.store_id == store.id))))
    if count >= MAX_PROJECTS_PER_STORE:
        raise _bad_request(f"You can show {MAX_PROJECTS_PER_STORE} projects. Remove one to add another.")
    _check_service(db, store.id, payload.service_id)
    project = ProviderProject(store_id=store.id, **payload.model_dump())
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def update_project(db: Session, user: User, project_id: str, payload) -> ProviderProject:
    project = _owned_project(db, user, project_id)
    _check_service(db, project.store_id, payload.service_id)
    for field, value in payload.model_dump().items():
        setattr(project, field, value)
    db.commit()
    db.refresh(project)
    return project


def delete_project(db: Session, user: User, project_id: str) -> None:
    project = _owned_project(db, user, project_id)
    urls = [image.image_url for image in project.images]
    db.delete(project)
    db.commit()
    for url in urls:
        remove_media_file(url)


async def add_project_images(
    db: Session, user: User, project_id: str, uploads, *, kind: str, caption: str | None
) -> ProviderProject:
    if kind not in IMAGE_KINDS:
        raise _bad_request("Choose gallery, before or after for these photos.")
    project = _owned_project(db, user, project_id)
    room = MAX_IMAGES_PER_PROJECT - len(project.images)
    if room <= 0:
        raise _bad_request(f"A project can show {MAX_IMAGES_PER_PROJECT} photos. Remove one to add another.")
    urls = await save_image_uploads(list(uploads or [])[:room], folder="services/projects")
    if not urls:
        raise _bad_request("No photo was received.")
    start = max((image.sort_order for image in project.images), default=-1) + 1
    for offset, url in enumerate(urls):
        db.add(
            ProviderProjectImage(
                project_id=project.id,
                image_url=url,
                caption=(caption or "").strip()[:255] or None,
                kind=kind,
                sort_order=start + offset,
            )
        )
    db.commit()
    db.refresh(project)
    return project


def delete_project_image(db: Session, user: User, project_id: str, image_id: str) -> ProviderProject:
    project = _owned_project(db, user, project_id)
    image = next((i for i in project.images if str(i.id) == str(image_id)), None)
    if image is None:
        raise _not_found("Photo not found.")
    url = image.image_url
    db.delete(image)
    db.commit()
    remove_media_file(url)
    db.refresh(project)
    return project
