"""Routes for a provider's past-work projects."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, UploadFile, status
from sqlalchemy.orm import Session

from app.controllers.provider_projects import (
    add_project_images,
    create_project,
    delete_project,
    delete_project_image,
    list_my_projects,
    update_project,
)
from app.core import idempotency
from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.service import ProviderProject
from app.models.user import User
from app.schemas.service import ProjectRead, ProjectWrite

router = APIRouter(prefix="/vendor/projects", tags=["vendor-projects"])
CurrentUser = Annotated[User, Depends(get_current_user)]


@router.get("", response_model=list[ProjectRead])
def get_my_projects(current_user: CurrentUser, db: Session = Depends(get_db)):
    return list_my_projects(db, current_user)


@router.post("", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
def post_project(
    payload: ProjectWrite,
    current_user: CurrentUser,
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    return idempotency.create_once(
        db, ProviderProject, "vendor-project", current_user.id, idempotency_key,
        lambda: create_project(db, current_user, payload),
    )


@router.put("/{project_id}", response_model=ProjectRead)
def put_project(
    project_id: str, payload: ProjectWrite, current_user: CurrentUser, db: Session = Depends(get_db)
):
    return update_project(db, current_user, project_id, payload)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_project(project_id: str, current_user: CurrentUser, db: Session = Depends(get_db)):
    delete_project(db, current_user, project_id)


@router.post("/{project_id}/images", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
async def post_project_images(
    project_id: str,
    current_user: CurrentUser,
    images: list[UploadFile] = File(...),
    kind: str = Form("gallery"),
    caption: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Add photographs. `kind` is gallery, before or after; pairs match by order."""
    return await add_project_images(db, current_user, project_id, images, kind=kind, caption=caption)


@router.delete("/{project_id}/images/{image_id}", response_model=ProjectRead)
def remove_project_image(
    project_id: str, image_id: str, current_user: CurrentUser, db: Session = Depends(get_db)
):
    return delete_project_image(db, current_user, project_id, image_id)
