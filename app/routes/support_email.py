"""The support desk's email: /api/admin/support-emails."""

from __future__ import annotations

import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from sqlalchemy.orm import Session

from app.controllers import support_email_controller as ctl
from app.core.admin_permissions import require_permission
from app.core.database import get_db
from app.core.rate_limit import limit_chat_message
from app.models import User
from app.schemas.chat import SupportAssignPayload
from app.schemas.support_email import (
    SupportDeskRead,
    SupportEmailDetailRead,
    SupportEmailSendAgain,
    SupportEmailSetAsideUpdate,
    SupportEmailStatusUpdate,
    SupportEmailThreadRead,
    SupportSavedReplyRead,
    SupportSavedReplyWrite,
)

router = APIRouter(prefix="/admin/support-emails", tags=["support-email"])

Db = Annotated[Session, Depends(get_db)]
Reader = Annotated[User, Depends(require_permission("support.view"))]
Responder = Annotated[User, Depends(require_permission("support.respond"))]
Manager = Annotated[User, Depends(require_permission("support.manage"))]


@router.get("", response_model=list[SupportEmailThreadRead])
def list_support_emails(_: Reader, db: Db, q: Annotated[str | None, Query(max_length=120)] = None):
    return ctl.list_threads(db, search=q)


@router.get("/desk", response_model=SupportDeskRead)
def get_support_desk(_: Reader, db: Db):
    """Who is on the desk, how fast email is answered, and whether it is still arriving."""
    return ctl.desk(db)


@router.get("/saved-replies", response_model=list[SupportSavedReplyRead])
def list_saved_replies(_: Reader, db: Db):
    return ctl.list_saved_replies(db)


@router.post("/saved-replies", response_model=SupportSavedReplyRead, status_code=201)
def add_saved_reply(payload: SupportSavedReplyWrite, admin: Responder, db: Db):
    return ctl.save_reply(db, admin, payload)


@router.put("/saved-replies/{reply_id}", response_model=SupportSavedReplyRead)
def change_saved_reply(reply_id: uuid.UUID, payload: SupportSavedReplyWrite, admin: Responder, db: Db):
    return ctl.save_reply(db, admin, payload, reply_id)


@router.delete("/saved-replies/{reply_id}", status_code=204)
def delete_saved_reply(reply_id: uuid.UUID, admin: Responder, db: Db):
    ctl.delete_saved_reply(db, admin, reply_id)


@router.get("/attachments/{attachment_id}")
def get_attachment(attachment_id: uuid.UUID, _: Reader, db: Db):
    data, kind, name, viewable = ctl.read_attachment(db, attachment_id)
    place = "inline" if viewable else "attachment"
    return Response(
        content=data,
        media_type=kind,
        headers={
            "Content-Disposition": f"{place}; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{thread_id}", response_model=SupportEmailDetailRead)
def get_support_email(thread_id: uuid.UUID, admin: Reader, db: Db):
    return ctl.open_thread(db, admin, thread_id)


@router.post("/{thread_id}/reply", response_model=SupportEmailDetailRead)
def reply_to_support_email(
    thread_id: uuid.UUID,
    admin: Responder,
    db: Db,
    body: Annotated[str, Form()],
    client_key: Annotated[str, Form(min_length=8, max_length=64)],
    seen_count: Annotated[int, Form()],
    files: Annotated[list[UploadFile] | None, File()] = None,
):
    limit_chat_message(admin)
    return ctl.reply(
        db, admin, thread_id, body=body, client_key=client_key, seen_count=seen_count, files=files or []
    )


@router.post("/{thread_id}/messages/{message_id}/send-again", response_model=SupportEmailDetailRead)
def send_reply_again(
    thread_id: uuid.UUID, message_id: uuid.UUID, payload: SupportEmailSendAgain, admin: Responder, db: Db
):
    limit_chat_message(admin)
    return ctl.send_again(db, admin, thread_id, message_id, seen_count=payload.seen_count)


@router.patch("/{thread_id}/status", response_model=SupportEmailDetailRead)
def update_support_email_status(thread_id: uuid.UUID, payload: SupportEmailStatusUpdate, admin: Manager, db: Db):
    return ctl.set_status(db, admin, thread_id, payload.status)


@router.post("/{thread_id}/assign", response_model=SupportEmailDetailRead)
def assign_support_email(thread_id: uuid.UUID, payload: SupportAssignPayload, admin: Responder, db: Db):
    return ctl.assign(db, admin, thread_id, payload.admin_user_id)


@router.patch("/{thread_id}/spam", response_model=SupportEmailDetailRead)
def update_support_email_spam(thread_id: uuid.UUID, payload: SupportEmailSetAsideUpdate, admin: Responder, db: Db):
    return ctl.set_spam(db, admin, thread_id, payload.spam)
