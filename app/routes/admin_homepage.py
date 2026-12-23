"""Admin endpoints for arranging the storefront home page.

Behind the `promotions` band, alongside banners, campaigns and flash events —
arranging the home page is merchandising, and the people who schedule a
campaign are the people who want it at the top of the page that week.

Nothing here writes to what shoppers see except `publish`. Editing changes the
draft; publishing copies the draft live and archives what it replaced.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.admin_permissions import require_permission
from app.core.database import get_db
from app.models import User
from app.routes.admin import RequirePromotionsAdmin
from app.schemas.homepage import (
    AdminHomepageLayoutRead,
    AdminHomepageWorkspaceRead,
    HomepageLayoutWrite,
)
from app.services.homepage_layout_service import (
    list_for_admin,
    publish_draft,
    restore,
    save_draft,
)

router = APIRouter(prefix="/admin/homepage", tags=["admin", "homepage"])

# Editing and publishing the homepage need the matching promotions action
# (SEC-001 follow-up); `promotions.view` alone -- the Content Manager's
# grant -- reads the workspace but cannot change what shoppers see.
RequirePromotionsUpdate = Annotated[User, Depends(require_permission("promotions.update"))]
RequirePromotionsPublish = Annotated[User, Depends(require_permission("promotions.publish"))]


def _serialise(layout) -> AdminHomepageLayoutRead:
    return AdminHomepageLayoutRead(
        id=str(layout.id),
        status=layout.status,
        sections=layout.sections or [],
        starts_at=layout.starts_at,
        ends_at=layout.ends_at,
        note=layout.note,
        published_at=layout.published_at,
        created_at=layout.created_at,
        updated_at=layout.updated_at,
    )


def _workspace(db: Session) -> AdminHomepageWorkspaceRead:
    data = list_for_admin(db)
    return AdminHomepageWorkspaceRead(
        draft=_serialise(data["draft"]),
        live=_serialise(data["live"]) if data["live"] else None,
        scheduled=[_serialise(layout) for layout in data["scheduled"]],
        history=[_serialise(layout) for layout in data["history"]],
        catalogue=data["catalogue"],
        has_unpublished_changes=data["has_unpublished_changes"],
    )


@router.get("/layout", response_model=AdminHomepageWorkspaceRead)
def get_layout_workspace(
    current_user: RequirePromotionsAdmin,
    db: Session = Depends(get_db),
):
    """The draft being edited, what is live, what is scheduled, and the history."""
    workspace = _workspace(db)
    db.commit()
    return workspace


@router.put("/layout/draft", response_model=AdminHomepageWorkspaceRead)
def put_layout_draft(
    current_user: RequirePromotionsUpdate,
    payload: HomepageLayoutWrite = Body(...),
    db: Session = Depends(get_db),
):
    """Save the working copy. Shoppers see nothing until it is published."""
    save_draft(db, payload, admin_id=current_user.id)
    workspace = _workspace(db)
    db.commit()
    return workspace


@router.post("/layout/publish", response_model=AdminHomepageWorkspaceRead)
def post_layout_publish(
    current_user: RequirePromotionsPublish,
    db: Session = Depends(get_db),
):
    """Make the working copy live, archiving the arrangement it replaces."""
    publish_draft(db, admin_id=current_user.id)
    workspace = _workspace(db)
    db.commit()
    return workspace


@router.post("/layout/{layout_id}/restore", response_model=AdminHomepageWorkspaceRead)
def post_layout_restore(
    layout_id: str,
    current_user: RequirePromotionsPublish,
    db: Session = Depends(get_db),
):
    """Copy an earlier arrangement back into the draft, for review before publishing."""
    try:
        restore(db, layout_id, admin_id=current_user.id)
    except ValueError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    workspace = _workspace(db)
    db.commit()
    return workspace
