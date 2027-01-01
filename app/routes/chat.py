import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Query, UploadFile, status
from sqlalchemy.orm import Session

from app.controllers.chat_controller import (
    assign_support_thread,
    delete_chat_message,
    ensure_booking_chat_thread,
    ensure_store_chat_thread,
    ensure_support_chat_thread,
    list_chat_messages,
    list_chat_threads,
    post_chat_message,
    update_support_thread_status,
)
from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.rate_limit import limit_chat_message
from app.models import User
from app.schemas.chat import (
    ChatMessageRead,
    ChatThreadEnsurePayload,
    ChatThreadRead,
    SupportAssignPayload,
    SupportChatStatusUpdate,
    SupportChatThreadEnsurePayload,
)

router = APIRouter(prefix="/chat", tags=["chat"])


@router.get("/threads", response_model=list[ChatThreadRead])
def get_chat_threads(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    scope: Literal["customer", "vendor", "support"] = Query(default="customer"),
):
    return list_chat_threads(db, current_user, scope=scope)


@router.post(
    "/threads/store/{store_id}",
    response_model=ChatThreadRead,
    status_code=status.HTTP_201_CREATED,
)
def create_or_get_store_thread(
    store_id: str,
    payload: ChatThreadEnsurePayload,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return ensure_store_chat_thread(db, current_user, store_id, payload)


@router.post(
    "/threads/booking/{booking_id}",
    response_model=ChatThreadRead,
    status_code=status.HTTP_201_CREATED,
)
def create_or_get_booking_thread(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return ensure_booking_chat_thread(db, current_user, booking_id)


@router.post(
    "/threads/support",
    response_model=ChatThreadRead,
    status_code=status.HTTP_201_CREATED,
)
def create_or_get_support_thread(
    payload: SupportChatThreadEnsurePayload,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return ensure_support_chat_thread(db, current_user, payload)


@router.get("/threads/{thread_id}/messages", response_model=list[ChatMessageRead])
def get_thread_messages(
    thread_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_chat_messages(db, current_user, thread_id)


@router.post(
    "/threads/{thread_id}/messages",
    response_model=ChatMessageRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_thread_message(
    thread_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    body: Annotated[str | None, Form(max_length=2000)] = None,
    attachment_duration_seconds: Annotated[int | None, Form(ge=0, le=3600)] = None,
    attachment: UploadFile | None = None,
):
    limit_chat_message(current_user)
    return await post_chat_message(
        db,
        current_user,
        thread_id,
        body=body,
        attachment=attachment,
        attachment_duration_seconds=attachment_duration_seconds,
    )


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_thread_message(
    message_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    delete_chat_message(db, current_user, message_id)


@router.patch("/threads/{thread_id}/support-status", response_model=ChatThreadRead)
def patch_support_thread_status(
    thread_id: str,
    payload: SupportChatStatusUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_support_thread_status(db, current_user, thread_id, payload)


@router.post("/threads/{thread_id}/assign", response_model=ChatThreadRead)
def assign_thread(
    thread_id: str,
    payload: SupportAssignPayload,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Give a support chat to another member of the desk."""
    return assign_support_thread(db, current_user, thread_id, payload.admin_user_id)
