"""Admin side of the Resources hub: the content-management desk.

Built on the guided-videos foundation rather than beside it: a video resource
can point at a `guide_videos` row (one asset for the app and the website), new
uploads reuse the guides Cloudinary signature, and the permissions mirror
`guides.view` / `guides.manage` as `resources.view` / `resources.manage`.

Every status change is recorded in the admin audit log.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import date, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.controllers.resource_controller import (
    build_detail,
    escape_like,
    lookup_maps,
    resource_fields,
    stats_for,
    utcnow,
    viewer_audiences,
)
from app.core.resource_links import resolve_video
from app.models import GuideVideo, Resource, ResourceCategory, User
from app.models.resource import (
    ResourceBookmark,
    ResourceFeedback,
    ResourcePlayEvent,
    ResourceSearchMiss,
    ResourceSection,
    ResourceSuggestion,
    ResourceView,
)
from app.schemas.resource import (
    AdminCategoryRead,
    AdminResourceList,
    AdminResourceRead,
    AdminSectionRead,
    AnalyticsAudienceViews,
    AnalyticsDaily,
    AnalyticsKindViews,
    AnalyticsLowHelpful,
    AnalyticsTermCount,
    AnalyticsTitleViews,
    AnalyticsTopResource,
    AnalyticsTotals,
    CategoryCreate,
    CategoryWrite,
    ResourceAnalytics,
    ResourceCreate,
    ResourceDetail,
    ResourceWrite,
    SectionConfig,
    SectionCreate,
    SectionWrite,
    SuggestionList,
    SuggestionRead,
    body_plain_text,
)
from app.services.event_log_service import record_admin_event
from app.services.media_service import remove_video_file

WORDS_PER_MINUTE = 200
LOW_HELPFUL_MIN_VOTES = 3


def _http(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _field_error(field: str | list[str], message: str) -> HTTPException:
    """A 422 in FastAPI's own validation shape, so the admin form can show the
    message next to the field it belongs to."""
    loc = ["body", *([field] if isinstance(field, str) else field)]
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=[{"type": "value_error", "loc": loc, "msg": message, "input": None}],
    )


def _audit(db: Session, admin: User, action: str, entity_type: str, entity_id, **metadata) -> None:
    record_admin_event(
        db,
        admin_user=admin,
        event_type="resources",
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id else None,
        metadata=metadata or None,
        commit=False,
    )


# --------------------------------------------------------------------------
# Slugs
# --------------------------------------------------------------------------


def slugify(text: str, max_length: int = 100) -> str:
    normalised = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalised.lower()).strip("-")
    slug = slug[:max_length].strip("-")
    return slug or "resource"


def _unique_slug(db: Session, model, base: str, exclude_id=None, max_length: int = 100) -> str:
    base = base[:max_length].strip("-") or "resource"
    candidate = base
    counter = 2
    while True:
        statement = select(model.id).where(model.slug == candidate)
        if exclude_id is not None:
            statement = statement.where(model.id != exclude_id)
        if db.scalar(statement) is None:
            return candidate
        suffix = f"-{counter}"
        candidate = f"{base[: max_length - len(suffix)].rstrip('-')}{suffix}"
        counter += 1


# --------------------------------------------------------------------------
# Resources
# --------------------------------------------------------------------------


def _get_resource(db: Session, resource_id: uuid.UUID) -> Resource:
    resource = db.get(Resource, resource_id)
    if resource is None:
        raise _http(status.HTTP_404_NOT_FOUND, "That resource no longer exists.")
    return resource


def _admin_read_from(
    resource: Resource,
    category: ResourceCategory | None,
    guide: GuideVideo | None,
    stats,
    creator_name: str | None,
) -> AdminResourceRead:
    now = utcnow()
    return AdminResourceRead(
        **resource_fields(resource, category, guide, stats),
        body=list(resource.body or []),
        status=resource.status,
        related_ids=list(resource.related_ids or []),
        guide_video_id=resource.guide_video_id,
        sort_order=resource.sort_order,
        created_at=resource.created_at,
        created_by=creator_name,
        category_id=resource.category_id,
        video_provider=resource.video_provider,
        video_url=resource.video_url,
        video_thumbnail_url=resource.video_thumbnail_url,
        video_public_id=resource.video_public_id,
        video_width=resource.video_width,
        video_height=resource.video_height,
        cta_label=resource.cta_label,
        cta_href=resource.cta_href,
        cta_requires=resource.cta_requires,
        is_scheduled=bool(
            resource.status == "published"
            and resource.published_at is not None
            and resource.published_at > now
        ),
    )


def _admin_read(db: Session, resource: Resource) -> AdminResourceRead:
    return _admin_read_many(db, [resource])[0]


def _admin_read_many(db: Session, resources: list[Resource]) -> list[AdminResourceRead]:
    categories, guides = lookup_maps(db, resources)
    stats = stats_for(db, [r.id for r in resources])
    creator_ids = {r.created_by for r in resources if r.created_by}
    creators = (
        dict(db.execute(select(User.id, User.full_name).where(User.id.in_(creator_ids))).all())
        if creator_ids
        else {}
    )
    return [
        _admin_read_from(
            r,
            categories.get(r.category_id) if r.category_id else None,
            guides.get(r.guide_video_id) if r.guide_video_id else None,
            stats.get(r.id),
            creators.get(r.created_by) if r.created_by else None,
        )
        for r in resources
    ]


def list_admin_resources(
    db: Session,
    *,
    status_filter: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> AdminResourceList:
    statement = select(Resource)
    if status_filter:
        statement = statement.where(Resource.status == status_filter)
    if kind:
        statement = statement.where(Resource.kind == kind)
    if q and q.strip():
        pattern = f"%{escape_like(q.strip())}%"
        statement = statement.where(
            or_(
                Resource.title.ilike(pattern, escape="\\"),
                Resource.slug.ilike(pattern, escape="\\"),
                Resource.summary.ilike(pattern, escape="\\"),
                Resource.search_keywords.ilike(pattern, escape="\\"),
            )
        )
    if category:
        try:
            statement = statement.where(Resource.category_id == uuid.UUID(category))
        except ValueError:
            statement = statement.join(
                ResourceCategory, ResourceCategory.id == Resource.category_id
            ).where(ResourceCategory.slug == category.strip().lower())

    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    resources = db.scalars(
        statement.order_by(Resource.updated_at.desc(), Resource.id).limit(limit).offset(offset)
    ).all()

    items = _admin_read_many(db, list(resources))
    return AdminResourceList(items=items, total=int(total))


def get_admin_resource(db: Session, resource_id: uuid.UUID) -> AdminResourceRead:
    return _admin_read(db, _get_resource(db, resource_id))


def _publish_problems(resource: Resource) -> list[tuple[str, str]]:
    problems = []
    if not (resource.summary or "").strip():
        problems.append(("summary", "Add a short summary before publishing."))
    if resource.kind == "video":
        if not resource.guide_video_id and not resource.video_url:
            problems.append((
                "video_url",
                "Attach a video before publishing: upload one, paste a YouTube or Vimeo link, "
                "or pick a guided video.",
            ))
    elif not resource.body:
        problems.append(("body", "Write some content before publishing."))
    if bool(resource.cta_label) != bool(resource.cta_href):
        problems.append(("cta_href", "Give the button both a label and a link."))
    return problems


def _require_publishable(resource: Resource) -> None:
    problems = _publish_problems(resource)
    if problems:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {"type": "value_error", "loc": ["body", field], "msg": message, "input": None}
                for field, message in problems
            ],
        )


def _apply_write(db: Session, resource: Resource, payload: ResourceWrite, admin: User) -> None:
    data = payload.model_dump(exclude_unset=True)
    previous_video = (resource.video_provider, resource.video_url, resource.video_public_id)

    if "body" in data:
        blocks = payload.body or []
        data["body"] = [block.model_dump(exclude_none=True) for block in blocks]

    if data.get("category_id") is not None and db.get(ResourceCategory, data["category_id"]) is None:
        raise _field_error("category_id", "That category doesn't exist.")

    if data.get("guide_video_id") is not None and db.get(GuideVideo, data["guide_video_id"]) is None:
        raise _field_error("guide_video_id", "That guided video no longer exists.")

    if "related_ids" in data:
        related = []
        for related_id in data["related_ids"] or []:
            if related_id == resource.id or related_id in related:
                continue
            related.append(related_id)
        if related:
            found = set(db.scalars(select(Resource.id).where(Resource.id.in_(related))).all())
            missing = [str(i) for i in related if i not in found]
            if missing:
                raise _field_error(
                    "related_ids", "Some related resources don't exist: " + ", ".join(missing)
                )
        data["related_ids"] = related

    if "audiences" in data and data["audiences"] is None:
        data.pop("audiences")
    if "tags" in data and data["tags"] is None:
        data["tags"] = []
    if "cta_requires" in data and data["cta_requires"] is None:
        data["cta_requires"] = "none"
    for field in ("kind", "title", "is_featured", "is_members_only", "sort_order"):
        if field in data and data[field] is None:
            data.pop(field)
    if "summary" in data and data["summary"] is None:
        data["summary"] = ""

    slug = data.pop("slug", None)
    new_status = data.pop("status", None)
    for field, value in data.items():
        setattr(resource, field, value)

    # Slug: explicit wins (must be free); otherwise derived once from the title.
    if slug:
        clash = db.scalar(select(Resource.id).where(Resource.slug == slug, Resource.id != resource.id))
        if clash is not None:
            raise _http(
                status.HTTP_409_CONFLICT,
                f"The slug '{slug}' is already used by another resource. Choose a different slug.",
            )
        resource.slug = slug
    elif not resource.slug:
        resource.slug = _unique_slug(db, Resource, slugify(resource.title), exclude_id=resource.id)

    # Video: one source at a time, and an embed URL only this server builds.
    if resource.guide_video_id and resource.video_url:
        if data.get("guide_video_id") and data.get("video_url"):
            raise _field_error("video_url", "Choose either a guided video or a video link, not both.")
        if "guide_video_id" in data:
            resource.video_url = None
        else:
            resource.guide_video_id = None
    if ("video_url" in data or "video_provider" in data) and resource.video_url:
        try:
            provider, url, embed = resolve_video(resource.video_url, resource.video_provider)
        except ValueError as exc:
            raise _field_error("video_url", str(exc)) from exc
        resource.video_provider, resource.video_url, resource.video_embed_url = provider, url, embed
        if provider in {"youtube", "vimeo"}:
            resource.video_public_id = None
    if not resource.video_url:
        resource.video_provider = None
        resource.video_embed_url = None
        resource.video_public_id = None

    # Derived search and reading-time fields.
    resource.body_text = body_plain_text(resource.body or [])
    resource.search_keywords = " ".join([*(resource.tags or []), resource.feature_key or ""]).strip()
    if "reading_minutes" not in data:
        words = len(f"{resource.summary} {resource.body_text}".split()) if resource.body else 0
        resource.reading_minutes = max(1, round(words / WORDS_PER_MINUTE)) if words else None

    if bool(resource.cta_label) != bool(resource.cta_href):
        field = "cta_label" if resource.cta_href else "cta_href"
        raise _field_error(field, "A button needs both a label and a link (or neither).")

    resource.updated_by = admin.id

    if new_status and new_status != resource.status:
        resource.status = new_status
        if new_status == "published" and resource.published_at is None:
            resource.published_at = utcnow()

    if resource.status == "published":
        _require_publishable(resource)

    replaced = previous_video[1] and previous_video[1] != resource.video_url
    if replaced and previous_video[0] == "cloudinary" and previous_video[2]:
        db.info.setdefault("resource_video_cleanup", []).append(previous_video)


def _cleanup_replaced_videos(db: Session) -> None:
    for _provider, url, public_id in db.info.pop("resource_video_cleanup", []):
        remove_video_file(url, public_id)


def create_resource(db: Session, payload: ResourceCreate, admin: User) -> AdminResourceRead:
    resource = Resource(
        kind=payload.kind,
        title=payload.title,
        slug="",
        status="draft",
        summary="",
        body=[],
        tags=[],
        audiences=["everyone"],
        related_ids=[],
        cta_requires="none",
        created_by=admin.id,
    )
    resource.id = uuid.uuid4()
    _apply_write(db, resource, payload, admin)
    db.add(resource)
    db.flush()
    _audit(db, admin, "resource.create", "resource", resource.id, title=resource.title, kind=resource.kind)
    db.commit()
    db.refresh(resource)
    return _admin_read(db, resource)


def update_resource(
    db: Session, resource_id: uuid.UUID, payload: ResourceWrite, admin: User
) -> AdminResourceRead:
    resource = _get_resource(db, resource_id)
    _apply_write(db, resource, payload, admin)
    _audit(
        db, admin, "resource.update", "resource", resource.id,
        fields=sorted(payload.model_fields_set),
    )
    db.commit()
    _cleanup_replaced_videos(db)
    db.refresh(resource)
    return _admin_read(db, resource)


def publish_resource(db: Session, resource_id: uuid.UUID, published_at, admin: User) -> AdminResourceRead:
    resource = _get_resource(db, resource_id)
    _require_publishable(resource)
    resource.status = "published"
    if published_at is not None:
        resource.published_at = published_at
    elif resource.published_at is None or resource.published_at > utcnow():
        # "Publish" with no date means now — including pulling a scheduled
        # resource forward.
        resource.published_at = utcnow()
    resource.updated_by = admin.id
    _audit(
        db, admin, "resource.publish", "resource", resource.id,
        published_at=resource.published_at.isoformat(),
    )
    db.commit()
    db.refresh(resource)
    return _admin_read(db, resource)


def _set_status(db: Session, resource_id: uuid.UUID, new_status: str, action: str, admin: User):
    resource = _get_resource(db, resource_id)
    previous = resource.status
    resource.status = new_status
    resource.updated_by = admin.id
    _audit(db, admin, action, "resource", resource.id, previous_status=previous)
    db.commit()
    db.refresh(resource)
    return _admin_read(db, resource)


def unpublish_resource(db: Session, resource_id: uuid.UUID, admin: User) -> AdminResourceRead:
    return _set_status(db, resource_id, "draft", "resource.unpublish", admin)


def archive_resource(db: Session, resource_id: uuid.UUID, admin: User) -> AdminResourceRead:
    return _set_status(db, resource_id, "archived", "resource.archive", admin)


def restore_resource(db: Session, resource_id: uuid.UUID, admin: User) -> AdminResourceRead:
    return _set_status(db, resource_id, "draft", "resource.restore", admin)


def delete_resource(db: Session, resource_id: uuid.UUID, admin: User) -> None:
    resource = _get_resource(db, resource_id)
    if resource.status != "draft":
        raise _http(
            status.HTTP_409_CONFLICT,
            "Only drafts can be deleted. Archive this resource instead so its history and "
            "links are kept.",
        )
    video = (resource.video_provider, resource.video_url, resource.video_public_id)
    _audit(db, admin, "resource.delete", "resource", resource.id, title=resource.title)
    db.delete(resource)
    db.commit()
    if video[0] == "cloudinary" and video[2]:
        remove_video_file(video[1], video[2])


def preview_resource(db: Session, resource_id: uuid.UUID, admin: User) -> ResourceDetail:
    resource = _get_resource(db, resource_id)
    return ResourceDetail(**build_detail(db, resource, admin, viewer_audiences(db, admin)))


def reorder_resources(db: Session, ids: list[uuid.UUID], admin: User) -> dict:
    resources = {r.id: r for r in db.scalars(select(Resource).where(Resource.id.in_(ids))).all()}
    for position, resource_id in enumerate(ids):
        if resource_id in resources:
            resources[resource_id].sort_order = position
    _audit(db, admin, "resource.reorder", "resource", None, count=len(resources))
    db.commit()
    return {"success": True}


def create_from_guide_video(db: Session, guide_video_id: uuid.UUID, admin: User) -> AdminResourceRead:
    guide = db.get(GuideVideo, guide_video_id)
    if guide is None:
        raise _http(status.HTTP_404_NOT_FOUND, "That guided video no longer exists.")
    resource = Resource(
        id=uuid.uuid4(),
        kind="video",
        status="draft",
        title=guide.title,
        slug=_unique_slug(db, Resource, slugify(guide.title)),
        summary=(guide.description or "")[:400],
        body=[],
        body_text="",
        search_keywords="",
        tags=[],
        audiences=["everyone"],
        related_ids=[],
        guide_video_id=guide.id,
        cover_image_url=guide.thumbnail_url,
        duration_seconds=guide.duration_seconds,
        cta_requires="none",
        created_by=admin.id,
        updated_by=admin.id,
    )
    db.add(resource)
    db.flush()
    _audit(db, admin, "resource.create_from_guide_video", "resource", resource.id, guide_video_id=str(guide.id))
    db.commit()
    db.refresh(resource)
    return _admin_read(db, resource)


# --------------------------------------------------------------------------
# Categories
# --------------------------------------------------------------------------


def _category_read(category: ResourceCategory, total: int, published: int) -> AdminCategoryRead:
    return AdminCategoryRead.model_validate(category).model_copy(
        update={"resource_count": total, "published_count": published, "count": published}
    )


def list_admin_categories(db: Session) -> list[AdminCategoryRead]:
    counts = {
        row[0]: (int(row[1]), int(row[2]))
        for row in db.execute(
            select(
                Resource.category_id,
                func.count(),
                func.count().filter(Resource.status == "published"),
            )
            .where(Resource.category_id.is_not(None))
            .group_by(Resource.category_id)
        ).all()
    }
    categories = db.scalars(
        select(ResourceCategory).order_by(ResourceCategory.sort_order, ResourceCategory.title)
    ).all()
    return [_category_read(c, *counts.get(c.id, (0, 0))) for c in categories]


def _get_category(db: Session, category_id: uuid.UUID) -> ResourceCategory:
    category = db.get(ResourceCategory, category_id)
    if category is None:
        raise _http(status.HTTP_404_NOT_FOUND, "That category no longer exists.")
    return category


def _apply_category(db: Session, category: ResourceCategory, payload: CategoryWrite) -> None:
    data = payload.model_dump(exclude_unset=True)
    slug = data.pop("slug", None)
    for field in ("title", "sort_order", "is_active"):
        if field in data and data[field] is None:
            data.pop(field)
    for field, value in data.items():
        setattr(category, field, value)
    if slug:
        clash = db.scalar(
            select(ResourceCategory.id).where(
                ResourceCategory.slug == slug, ResourceCategory.id != category.id
            )
        )
        if clash is not None:
            raise _http(status.HTTP_409_CONFLICT, f"The slug '{slug}' is already used by another category.")
        category.slug = slug
    elif not category.slug:
        category.slug = _unique_slug(
            db, ResourceCategory, slugify(category.title, 70), exclude_id=category.id, max_length=80
        )


def create_category(db: Session, payload: CategoryCreate, admin: User) -> AdminCategoryRead:
    category = ResourceCategory(id=uuid.uuid4(), slug="", title=payload.title)
    if payload.sort_order is None:
        category.sort_order = (db.scalar(select(func.max(ResourceCategory.sort_order))) or 0) + 1
    _apply_category(db, category, payload)
    db.add(category)
    db.flush()
    _audit(db, admin, "resource_category.create", "resource_category", category.id, title=category.title)
    db.commit()
    db.refresh(category)
    return _category_read(category, 0, 0)


def update_category(
    db: Session, category_id: uuid.UUID, payload: CategoryWrite, admin: User
) -> AdminCategoryRead:
    category = _get_category(db, category_id)
    _apply_category(db, category, payload)
    _audit(db, admin, "resource_category.update", "resource_category", category.id)
    db.commit()
    db.refresh(category)
    return next(c for c in list_admin_categories(db) if c.id == category.id)


def delete_category(db: Session, category_id: uuid.UUID, admin: User) -> None:
    category = _get_category(db, category_id)
    used = db.scalar(select(func.count()).where(Resource.category_id == category.id)) or 0
    if used:
        raise _http(
            status.HTTP_409_CONFLICT,
            f"{used} resource{'s' if used != 1 else ''} still use this category. Move them or "
            "deactivate the category instead.",
        )
    _audit(db, admin, "resource_category.delete", "resource_category", category.id, title=category.title)
    db.delete(category)
    db.commit()


def reorder_categories(db: Session, ids: list[uuid.UUID], admin: User) -> dict:
    rows = {c.id: c for c in db.scalars(select(ResourceCategory).where(ResourceCategory.id.in_(ids)))}
    for position, category_id in enumerate(ids):
        if category_id in rows:
            rows[category_id].sort_order = position
    _audit(db, admin, "resource_category.reorder", "resource_category", None, count=len(rows))
    db.commit()
    return {"success": True}


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------


def list_admin_sections(db: Session) -> list[AdminSectionRead]:
    rows = db.scalars(
        select(ResourceSection).order_by(ResourceSection.sort_order, ResourceSection.created_at)
    ).all()
    return [AdminSectionRead.model_validate(row) for row in rows]


def _get_section(db: Session, section_id: uuid.UUID) -> ResourceSection:
    section = db.get(ResourceSection, section_id)
    if section is None:
        raise _http(status.HTTP_404_NOT_FOUND, "That section no longer exists.")
    return section


def _validated_config(db: Session, kind: str, config: SectionConfig) -> dict:
    if kind == "collection" and not config.resource_ids:
        raise _field_error(["config", "resource_ids"], "A collection needs at least one resource.")
    if kind == "category" and not config.category_id:
        raise _field_error(["config", "category_id"], "Choose the category this row shows.")
    if kind == "kind" and not config.kind:
        raise _field_error(["config", "kind"], "Choose the type of resource this row shows.")
    if config.category_id and db.get(ResourceCategory, config.category_id) is None:
        raise _field_error(["config", "category_id"], "That category doesn't exist.")
    if config.resource_ids:
        found = set(db.scalars(select(Resource.id).where(Resource.id.in_(config.resource_ids))).all())
        missing = [str(i) for i in config.resource_ids if i not in found]
        if missing:
            raise _field_error(
                ["config", "resource_ids"], "Some resources in this row don't exist: " + ", ".join(missing)
            )
    return config.model_dump(mode="json", exclude_none=True)


def create_section(db: Session, payload: SectionCreate, admin: User) -> AdminSectionRead:
    config = _validated_config(db, payload.kind, payload.config or SectionConfig())
    sort_order = payload.sort_order
    if sort_order is None:
        sort_order = (db.scalar(select(func.max(ResourceSection.sort_order))) or 0) + 1
    section = ResourceSection(
        id=uuid.uuid4(),
        title=payload.title,
        subtitle=payload.subtitle,
        kind=payload.kind,
        config=config,
        sort_order=sort_order,
        is_enabled=True if payload.is_enabled is None else payload.is_enabled,
    )
    db.add(section)
    db.flush()
    _audit(db, admin, "resource_section.create", "resource_section", section.id, title=section.title)
    db.commit()
    db.refresh(section)
    return AdminSectionRead.model_validate(section)


def update_section(
    db: Session, section_id: uuid.UUID, payload: SectionWrite, admin: User
) -> AdminSectionRead:
    section = _get_section(db, section_id)
    data = payload.model_dump(exclude_unset=True)
    kind = data.get("kind") or section.kind
    if "config" in data or "kind" in data:
        config = payload.config if payload.config is not None else SectionConfig(**(section.config or {}))
        section.config = _validated_config(db, kind, config)
    section.kind = kind
    for field in ("title", "subtitle", "sort_order", "is_enabled"):
        if field in data and (data[field] is not None or field == "subtitle"):
            setattr(section, field, data[field])
    _audit(db, admin, "resource_section.update", "resource_section", section.id)
    db.commit()
    db.refresh(section)
    return AdminSectionRead.model_validate(section)


def delete_section(db: Session, section_id: uuid.UUID, admin: User) -> None:
    section = _get_section(db, section_id)
    _audit(db, admin, "resource_section.delete", "resource_section", section.id, title=section.title)
    db.delete(section)
    db.commit()


def reorder_sections(db: Session, ids: list[uuid.UUID], admin: User) -> dict:
    rows = {s.id: s for s in db.scalars(select(ResourceSection).where(ResourceSection.id.in_(ids)))}
    for position, section_id in enumerate(ids):
        if section_id in rows:
            rows[section_id].sort_order = position
    _audit(db, admin, "resource_section.reorder", "resource_section", None, count=len(rows))
    db.commit()
    return {"success": True}


# --------------------------------------------------------------------------
# Suggestions
# --------------------------------------------------------------------------


def _suggestion_read(row: ResourceSuggestion) -> SuggestionRead:
    return SuggestionRead(
        id=row.id,
        topic=row.topic,
        details=row.details,
        audience=row.audience,
        status=row.status,
        from_signed_in_user=row.user_id is not None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def list_suggestions(
    db: Session, status_filter: str | None, limit: int = 50, offset: int = 0
) -> SuggestionList:
    statement = select(ResourceSuggestion)
    if status_filter:
        statement = statement.where(ResourceSuggestion.status == status_filter)
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    rows = db.scalars(
        statement.order_by(ResourceSuggestion.created_at.desc()).limit(limit).offset(offset)
    ).all()
    return SuggestionList(items=[_suggestion_read(r) for r in rows], total=int(total))


def update_suggestion(
    db: Session, suggestion_id: uuid.UUID, new_status: str, admin: User
) -> SuggestionRead:
    row = db.get(ResourceSuggestion, suggestion_id)
    if row is None:
        raise _http(status.HTTP_404_NOT_FOUND, "That suggestion no longer exists.")
    row.status = new_status
    _audit(db, admin, "resource_suggestion.update", "resource_suggestion", row.id, status=new_status)
    db.commit()
    db.refresh(row)
    return _suggestion_read(row)


# --------------------------------------------------------------------------
# Analytics — aggregates only
# --------------------------------------------------------------------------


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def resource_analytics(db: Session, days: int) -> ResourceAnalytics:
    today = utcnow().date()
    since: date = today - timedelta(days=days - 1)
    since_dt = utcnow() - timedelta(days=days)

    views_q = select(ResourceView).where(ResourceView.view_date >= since).subquery()
    plays_q = select(ResourcePlayEvent).where(ResourcePlayEvent.event_date >= since).subquery()

    total_views = db.scalar(select(func.count()).select_from(views_q)) or 0
    unique_viewers = db.scalar(select(func.count(func.distinct(views_q.c.viewer_key)))) or 0
    plays = db.scalar(select(func.count()).select_from(plays_q).where(plays_q.c.event == "play")) or 0
    completions = (
        db.scalar(select(func.count()).select_from(plays_q).where(plays_q.c.event == "complete")) or 0
    )
    bookmarks = (
        db.scalar(select(func.count()).where(ResourceBookmark.created_at >= since_dt)) or 0
    )
    helpful_row = db.execute(
        select(
            func.count().filter(ResourceFeedback.helpful.is_(True)),
            func.count().filter(ResourceFeedback.helpful.is_(False)),
        ).where(ResourceFeedback.updated_at >= since_dt)
    ).one()

    views_by_resource = dict(
        db.execute(select(views_q.c.resource_id, func.count()).group_by(views_q.c.resource_id)).all()
    )
    play_rows = db.execute(
        select(
            plays_q.c.resource_id,
            func.count().filter(plays_q.c.event == "play"),
            func.count().filter(plays_q.c.event == "complete"),
        ).group_by(plays_q.c.resource_id)
    ).all()
    plays_by_resource = {row[0]: (int(row[1]), int(row[2])) for row in play_rows}

    ranked_ids = sorted(
        set(views_by_resource) | set(plays_by_resource),
        key=lambda rid: (-int(views_by_resource.get(rid, 0)), -plays_by_resource.get(rid, (0, 0))[0]),
    )[:10]
    resources = (
        {r.id: r for r in db.scalars(select(Resource).where(Resource.id.in_(ranked_ids)))}
        if ranked_ids
        else {}
    )
    feedback_all = stats_for(db, ranked_ids)
    top = []
    for rid in ranked_ids:
        resource = resources.get(rid)
        if resource is None:
            continue
        resource_plays, resource_completes = plays_by_resource.get(rid, (0, 0))
        stats = feedback_all.get(rid)
        votes = (stats.helpful + stats.not_helpful) if stats else 0
        top.append(
            AnalyticsTopResource(
                id=rid,
                title=resource.title,
                kind=resource.kind,
                views=int(views_by_resource.get(rid, 0)),
                plays=resource_plays,
                completion_rate=_rate(resource_completes, resource_plays),
                helpful_rate=_rate(stats.helpful, votes) if stats else None,
            )
        )

    by_category = db.execute(
        select(ResourceCategory.title, func.count())
        .select_from(views_q)
        .join(Resource, Resource.id == views_q.c.resource_id)
        .outerjoin(ResourceCategory, ResourceCategory.id == Resource.category_id)
        .group_by(ResourceCategory.title)
        .order_by(func.count().desc())
    ).all()
    by_kind = db.execute(
        select(Resource.kind, func.count())
        .select_from(views_q)
        .join(Resource, Resource.id == views_q.c.resource_id)
        .group_by(Resource.kind)
        .order_by(func.count().desc())
    ).all()
    by_audience = db.execute(
        select(views_q.c.viewer_audience, func.count())
        .group_by(views_q.c.viewer_audience)
        .order_by(func.count().desc())
    ).all()
    misses = db.execute(
        select(ResourceSearchMiss.term, func.sum(ResourceSearchMiss.count))
        .where(ResourceSearchMiss.day >= since)
        .group_by(ResourceSearchMiss.term)
        .order_by(func.sum(ResourceSearchMiss.count).desc(), ResourceSearchMiss.term)
        .limit(20)
    ).all()

    helpful_count = func.count().filter(ResourceFeedback.helpful.is_(True))
    not_helpful_count = func.count().filter(ResourceFeedback.helpful.is_(False))
    low_rows = db.execute(
        select(Resource.id, Resource.title, helpful_count, not_helpful_count)
        .join(ResourceFeedback, ResourceFeedback.resource_id == Resource.id)
        .group_by(Resource.id, Resource.title)
        .having(func.count() >= LOW_HELPFUL_MIN_VOTES)
        .having(not_helpful_count > helpful_count)
        .order_by(not_helpful_count.desc(), Resource.title)
        .limit(10)
    ).all()

    daily_views = dict(
        db.execute(select(views_q.c.view_date, func.count()).group_by(views_q.c.view_date)).all()
    )
    daily_plays = dict(
        db.execute(
            select(plays_q.c.event_date, func.count())
            .where(plays_q.c.event == "play")
            .group_by(plays_q.c.event_date)
        ).all()
    )
    daily = [
        AnalyticsDaily(
            date=since + timedelta(days=offset),
            views=int(daily_views.get(since + timedelta(days=offset), 0)),
            plays=int(daily_plays.get(since + timedelta(days=offset), 0)),
        )
        for offset in range(days)
    ]

    return ResourceAnalytics(
        days=days,
        totals=AnalyticsTotals(
            views=int(total_views),
            unique_viewers=int(unique_viewers),
            plays=int(plays),
            completions=int(completions),
            bookmarks=int(bookmarks),
            helpful=int(helpful_row[0]),
            not_helpful=int(helpful_row[1]),
        ),
        top_resources=top,
        by_category=[
            AnalyticsTitleViews(title=t or "Uncategorised", views=int(v)) for t, v in by_category
        ],
        by_kind=[AnalyticsKindViews(kind=k, views=int(v)) for k, v in by_kind],
        by_audience=[AnalyticsAudienceViews(audience=a, views=int(v)) for a, v in by_audience],
        zero_result_searches=[AnalyticsTermCount(term=t, count=int(c)) for t, c in misses],
        low_helpful=[
            AnalyticsLowHelpful(id=rid, title=title, helpful=int(h), not_helpful=int(n))
            for rid, title, h, n in low_rows
        ],
        daily=daily,
    )
