"""Reporting content and blocking people, and the admin's list of reports."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.controllers.safety_controller import (
    count_open_reports,
    create_block,
    create_report,
    list_admin_reports,
    list_blocks,
    remove_block,
    resolve_report,
)
from app.core.admin_permissions import require_permission
from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.rate_limit import limit_block, limit_report
from app.models import User
from app.routes.admin_list_params import AdminListParams
from app.schemas.pagination import AdminPageRead
from app.schemas.safety import (
    AdminReportCount,
    AdminReportRead,
    AdminReportResolve,
    BlockCreate,
    BlockRead,
    ReportCreate,
    ReportReceived,
)

CurrentUser = Annotated[User, Depends(get_current_user)]
DB = Annotated[Session, Depends(get_db)]
CanViewReports = Annotated[User, Depends(require_permission("reviews.view", "reviews.moderate"))]
CanModerate = Annotated[User, Depends(require_permission("reviews.moderate"))]

router = APIRouter(prefix="/safety", tags=["safety"])
admin_router = APIRouter(prefix="/admin/reports", tags=["admin", "safety"])


@router.post("/reports", response_model=ReportReceived, status_code=status.HTTP_201_CREATED)
def post_report(payload: ReportCreate, current_user: CurrentUser, db: DB):
    limit_report(current_user)
    create_report(db, current_user, payload)
    return ReportReceived()


@router.get("/blocks", response_model=list[BlockRead])
def get_blocks(current_user: CurrentUser, db: DB):
    return list_blocks(db, current_user)


@router.post("/blocks", response_model=BlockRead, status_code=status.HTTP_201_CREATED)
def post_block(payload: BlockCreate, current_user: CurrentUser, db: DB):
    limit_block(current_user)
    return create_block(db, current_user, payload)


@router.delete("/blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_block(block_id: uuid.UUID, current_user: CurrentUser, db: DB):
    remove_block(db, current_user, block_id)


@admin_router.get("", response_model=AdminPageRead[AdminReportRead])
def get_reports(
    _: CanViewReports, page: AdminListParams, db: DB, view: Literal["open", "closed"] = "open"
):
    limit, offset = page
    return list_admin_reports(db, view=view, limit=limit, offset=offset)


@admin_router.get("/count", response_model=AdminReportCount)
def get_open_report_count(_: CanViewReports, db: DB):
    return AdminReportCount(open=count_open_reports(db))


@admin_router.post("/{report_id}/resolve", response_model=AdminReportRead)
def post_resolve_report(
    report_id: uuid.UUID, payload: AdminReportResolve, current_user: CanModerate, db: DB
):
    return resolve_report(db, current_user, report_id, payload.action)
