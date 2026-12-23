"""Resources hub routes: the public library at /resources and its admin desk.

Static paths are declared before `/{slug}` and `/{resource_id}` on purpose:
FastAPI matches in order, and a parameterised route would otherwise swallow
`/home` or `/categories` and answer 404 / 422.
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.controllers import admin_resource_controller as admin_ctl
from app.controllers import resource_controller as ctl
from app.core.admin_permissions import require_permission
from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.core.rate_limit import limit_resource_suggestion
from app.models import User
from app.schemas.guide import CloudinaryVideoSignature
from app.schemas.resource import (
    AdminCategoryRead,
    AdminResourceList,
    AdminResourceRead,
    AdminSectionRead,
    Audience,
    CategoryCreate,
    CategoryWithCount,
    CategoryWrite,
    FeedbackCounts,
    FeedbackPayload,
    PlayPayload,
    PublishPayload,
    ReorderPayload,
    ResourceAnalytics,
    ResourceCreate,
    ResourceDetail,
    ResourceHomeResponse,
    ResourceItemsResponse,
    ResourceKind,
    ResourceListResponse,
    ResourceStatus,
    ResourceWrite,
    SectionCreate,
    SectionWrite,
    SuggestionCreate,
    SuggestionList,
    SuggestionRead,
    SuggestionStatus,
    SuggestionUpdate,
    VisitorPayload,
    check_visitor_id,
)
from app.services.media_service import build_video_upload_signature

OptionalUser = Annotated[User | None, Depends(get_optional_current_user)]
CurrentUser = Annotated[User, Depends(get_current_user)]
RequireResourcesView = Annotated[
    User, Depends(require_permission("resources.view", "resources.manage"))
]
RequireResourcesManage = Annotated[User, Depends(require_permission("resources.manage"))]

router = APIRouter(prefix="/resources", tags=["resources"])
admin_router = APIRouter(prefix="/admin/resources", tags=["admin", "resources"])


def _visitor(visitor_id: str | None) -> str | None:
    try:
        return check_visitor_id(visitor_id)
    except ValueError:
        # A malformed id on a read is ignored rather than failing the page.
        return None


# ==========================================================================
# Public
# ==========================================================================


@router.get("/home", response_model=ResourceHomeResponse)
def resources_home(
    current_user: OptionalUser,
    db: Session = Depends(get_db),
    audience: Audience | None = None,
):
    """`audience` narrows every section to that audience plus "everyone"."""
    return ctl.get_home(db, current_user, audience)


@router.get("/categories", response_model=list[CategoryWithCount])
def resources_categories(current_user: OptionalUser, db: Session = Depends(get_db)):
    return ctl.list_categories(db, current_user)


@router.get("/me/bookmarks", response_model=ResourceItemsResponse)
def my_resource_bookmarks(current_user: CurrentUser, db: Session = Depends(get_db)):
    return ResourceItemsResponse(items=ctl.list_bookmarks(db, current_user))


@router.get("/me/history", response_model=ResourceItemsResponse)
def my_resource_history(current_user: CurrentUser, db: Session = Depends(get_db)):
    return ResourceItemsResponse(items=ctl.list_history(db, current_user))


@router.post("/suggestions", status_code=status.HTTP_201_CREATED)
def suggest_resource(
    payload: SuggestionCreate,
    request: Request,
    current_user: OptionalUser,
    db: Session = Depends(get_db),
):
    limit_resource_suggestion(request, current_user)
    suggestion = ctl.create_suggestion(db, payload, current_user)
    return {"id": str(suggestion.id), "status": suggestion.status}


@router.get("", response_model=ResourceListResponse)
def list_resources(
    current_user: OptionalUser,
    db: Session = Depends(get_db),
    q: Annotated[str | None, Query(max_length=200)] = None,
    kind: ResourceKind | None = None,
    category: Annotated[str | None, Query(max_length=80)] = None,
    audience: Audience | None = None,
    tag: Annotated[str | None, Query(max_length=40)] = None,
    sort: Literal["recommended", "newest", "popular", "relevance"] | None = None,
    limit: Annotated[int, Query(ge=1, le=60)] = 24,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
):
    return ctl.list_resources(
        db,
        current_user,
        q=q,
        kind=kind,
        category=category,
        audience=audience,
        tag=tag,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get("/{slug}", response_model=ResourceDetail)
def resource_detail(
    slug: str,
    current_user: OptionalUser,
    db: Session = Depends(get_db),
    visitor_id: Annotated[str | None, Query(max_length=64)] = None,
):
    return ctl.get_resource_detail(db, slug, current_user, _visitor(visitor_id))


@router.post("/{slug}/view", status_code=status.HTTP_204_NO_CONTENT)
def resource_view(
    slug: str,
    current_user: OptionalUser,
    db: Session = Depends(get_db),
    payload: VisitorPayload | None = None,
):
    ctl.record_view(db, slug, current_user, payload.visitor_id if payload else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{slug}/play", status_code=status.HTTP_204_NO_CONTENT)
def resource_play(
    slug: str,
    payload: PlayPayload,
    current_user: OptionalUser,
    db: Session = Depends(get_db),
):
    ctl.record_play(db, slug, current_user, payload.visitor_id, payload.event)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{slug}/feedback", response_model=FeedbackCounts)
def resource_feedback(
    slug: str,
    payload: FeedbackPayload,
    current_user: OptionalUser,
    db: Session = Depends(get_db),
):
    return ctl.record_feedback(db, slug, current_user, payload.visitor_id, payload.helpful)


@router.put("/{slug}/bookmark", status_code=status.HTTP_204_NO_CONTENT)
def bookmark_resource(slug: str, current_user: CurrentUser, db: Session = Depends(get_db)):
    ctl.add_bookmark(db, slug, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{slug}/bookmark", status_code=status.HTTP_204_NO_CONTENT)
def unbookmark_resource(slug: str, current_user: CurrentUser, db: Session = Depends(get_db)):
    ctl.remove_bookmark(db, slug, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================================================
# Admin — static paths first
# ==========================================================================


@admin_router.get("/analytics", response_model=ResourceAnalytics)
def admin_resource_analytics(
    current_user: RequireResourcesView,
    db: Session = Depends(get_db),
    days: Literal["7", "30", "90"] = "30",
):
    return admin_ctl.resource_analytics(db, int(days))


@admin_router.post("/upload-signature", response_model=CloudinaryVideoSignature)
def admin_resource_upload_signature(
    current_user: RequireResourcesManage,
    kind: Literal["video", "image"] = "video",
):
    """A short-lived, folder-scoped Cloudinary signature — the guided-videos
    mechanism, reachable with Resources permissions. `kind=image` signs a
    cover or step image upload instead of a video."""
    if kind == "image":
        return build_video_upload_signature("resources/images", resource_type="image")
    return build_video_upload_signature("resources/videos")


# --- Categories -----------------------------------------------------------


@admin_router.get("/categories", response_model=list[AdminCategoryRead])
def admin_list_categories(current_user: RequireResourcesView, db: Session = Depends(get_db)):
    return admin_ctl.list_admin_categories(db)


@admin_router.post(
    "/categories", response_model=AdminCategoryRead, status_code=status.HTTP_201_CREATED
)
def admin_create_category(
    payload: CategoryCreate, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.create_category(db, payload, current_user)


@admin_router.post("/categories/reorder")
def admin_reorder_categories(
    payload: ReorderPayload, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.reorder_categories(db, payload.ids, current_user)


@admin_router.patch("/categories/{category_id}", response_model=AdminCategoryRead)
def admin_update_category(
    category_id: uuid.UUID,
    payload: CategoryWrite,
    current_user: RequireResourcesManage,
    db: Session = Depends(get_db),
):
    return admin_ctl.update_category(db, category_id, payload, current_user)


@admin_router.delete("/categories/{category_id}")
def admin_delete_category(
    category_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    admin_ctl.delete_category(db, category_id, current_user)
    return {"success": True}


# --- Sections -------------------------------------------------------------


@admin_router.get("/sections", response_model=list[AdminSectionRead])
def admin_list_sections(current_user: RequireResourcesView, db: Session = Depends(get_db)):
    return admin_ctl.list_admin_sections(db)


@admin_router.post("/sections", response_model=AdminSectionRead, status_code=status.HTTP_201_CREATED)
def admin_create_section(
    payload: SectionCreate, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.create_section(db, payload, current_user)


@admin_router.post("/sections/reorder")
def admin_reorder_sections(
    payload: ReorderPayload, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.reorder_sections(db, payload.ids, current_user)


@admin_router.patch("/sections/{section_id}", response_model=AdminSectionRead)
def admin_update_section(
    section_id: uuid.UUID,
    payload: SectionWrite,
    current_user: RequireResourcesManage,
    db: Session = Depends(get_db),
):
    return admin_ctl.update_section(db, section_id, payload, current_user)


@admin_router.delete("/sections/{section_id}")
def admin_delete_section(
    section_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    admin_ctl.delete_section(db, section_id, current_user)
    return {"success": True}


# --- Suggestions ----------------------------------------------------------


@admin_router.get("/suggestions", response_model=SuggestionList)
def admin_list_suggestions(
    current_user: RequireResourcesView,
    db: Session = Depends(get_db),
    status_filter: Annotated[SuggestionStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return admin_ctl.list_suggestions(db, status_filter, limit, offset)


@admin_router.patch("/suggestions/{suggestion_id}", response_model=SuggestionRead)
def admin_update_suggestion(
    suggestion_id: uuid.UUID,
    payload: SuggestionUpdate,
    current_user: RequireResourcesManage,
    db: Session = Depends(get_db),
):
    return admin_ctl.update_suggestion(db, suggestion_id, payload.status, current_user)


# --- Resources ------------------------------------------------------------


@admin_router.get("", response_model=AdminResourceList)
def admin_list_resources(
    current_user: RequireResourcesView,
    db: Session = Depends(get_db),
    status_filter: Annotated[ResourceStatus | None, Query(alias="status")] = None,
    kind: ResourceKind | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category: Annotated[str | None, Query(max_length=80)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return admin_ctl.list_admin_resources(
        db,
        status_filter=status_filter,
        kind=kind,
        q=q,
        category=category,
        limit=limit,
        offset=offset,
    )


@admin_router.post("", response_model=AdminResourceRead, status_code=status.HTTP_201_CREATED)
def admin_create_resource(
    payload: ResourceCreate, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.create_resource(db, payload, current_user)


@admin_router.post("/reorder")
def admin_reorder_resources(
    payload: ReorderPayload, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.reorder_resources(db, payload.ids, current_user)


@admin_router.post(
    "/from-guide-video/{guide_video_id}",
    response_model=AdminResourceRead,
    status_code=status.HTTP_201_CREATED,
)
def admin_resource_from_guide_video(
    guide_video_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.create_from_guide_video(db, guide_video_id, current_user)


@admin_router.get("/{resource_id}", response_model=AdminResourceRead)
def admin_get_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesView, db: Session = Depends(get_db)
):
    return admin_ctl.get_admin_resource(db, resource_id)


@admin_router.get("/{resource_id}/preview", response_model=ResourceDetail)
def admin_preview_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesView, db: Session = Depends(get_db)
):
    return admin_ctl.preview_resource(db, resource_id, current_user)


@admin_router.patch("/{resource_id}", response_model=AdminResourceRead)
def admin_update_resource(
    resource_id: uuid.UUID,
    payload: ResourceWrite,
    current_user: RequireResourcesManage,
    db: Session = Depends(get_db),
):
    return admin_ctl.update_resource(db, resource_id, payload, current_user)


@admin_router.delete("/{resource_id}")
def admin_delete_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    admin_ctl.delete_resource(db, resource_id, current_user)
    return {"success": True}


@admin_router.post("/{resource_id}/publish", response_model=AdminResourceRead)
def admin_publish_resource(
    resource_id: uuid.UUID,
    current_user: RequireResourcesManage,
    db: Session = Depends(get_db),
    payload: PublishPayload | None = None,
):
    return admin_ctl.publish_resource(
        db, resource_id, payload.published_at if payload else None, current_user
    )


@admin_router.post("/{resource_id}/unpublish", response_model=AdminResourceRead)
def admin_unpublish_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.unpublish_resource(db, resource_id, current_user)


@admin_router.post("/{resource_id}/archive", response_model=AdminResourceRead)
def admin_archive_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.archive_resource(db, resource_id, current_user)


@admin_router.post("/{resource_id}/restore", response_model=AdminResourceRead)
def admin_restore_resource(
    resource_id: uuid.UUID, current_user: RequireResourcesManage, db: Session = Depends(get_db)
):
    return admin_ctl.restore_resource(db, resource_id, current_user)
