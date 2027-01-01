from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints


class SupportEmailThreadRead(BaseModel):
    id: uuid.UUID
    subject: str
    customer_email: str
    customer_name: str | None = None
    customer_user_id: uuid.UUID | None = None
    status: Literal["waiting_on_admin", "waiting_on_customer", "resolved"]
    set_aside: Literal["spam", "automatic"] | None = None
    assigned_admin_user_id: uuid.UUID | None = None
    assigned_admin_name: str | None = None
    waiting_since: datetime | None = None
    resolved_at: datetime | None = None
    unread_count: int = 0
    #: Sent back with a reply, to show that all of it had been read.
    message_count: int = 0
    last_message_text: str = ""
    last_message_at: datetime
    created_at: datetime


class SupportEmailAttachmentRead(BaseModel):
    id: uuid.UUID
    filename: str
    content_type: str
    size: int
    #: False: too large to keep here, or storage was down. It is still in Gmail.
    available: bool


class SupportEmailMessageRead(BaseModel):
    id: uuid.UUID
    direction: Literal["in", "out"]
    from_name: str | None = None
    from_email: str
    reply_to: str | None = None
    copied_to: list[str] = []
    body: str
    quoted: str = ""
    sender_confirmed: bool | None = None
    author_user_id: uuid.UUID | None = None
    author_name: str | None = None
    delivery: Literal["sending", "sent", "failed", "unconfirmed"] | None = None
    delivery_problem: str | None = None
    answered_after_seconds: int | None = None
    attachments: list[SupportEmailAttachmentRead] = []
    sent_at: datetime


class SupportCustomerOrderRead(BaseModel):
    id: uuid.UUID
    order_number: str
    status: str
    delivery_status: str
    total_amount: float
    created_at: datetime


class SupportCustomerRead(BaseModel):
    """The ODOS account behind an email address."""

    user_id: uuid.UUID
    name: str
    joined_at: datetime
    #: None when the reader's role doesn't include orders.
    orders: list[SupportCustomerOrderRead] | None = None
    order_count: int | None = None


class SupportEmailEarlierRead(BaseModel):
    id: uuid.UUID
    subject: str
    status: str
    last_message_at: datetime


class SupportEmailHistoryRead(BaseModel):
    action: str
    by: str
    to: str | None = None
    at: datetime


class SupportEmailDetailRead(BaseModel):
    thread: SupportEmailThreadRead
    messages: list[SupportEmailMessageRead]
    customer: SupportCustomerRead | None = None
    earlier: list[SupportEmailEarlierRead] = []
    history: list[SupportEmailHistoryRead] = []


class SupportEmailSendAgain(BaseModel):
    seen_count: int


class SupportEmailStatusUpdate(BaseModel):
    status: Literal["waiting_on_admin", "resolved"]


class SupportEmailSetAsideUpdate(BaseModel):
    spam: bool


class SupportDeskPersonRead(BaseModel):
    id: uuid.UUID
    name: str
    open_conversations: int
    replies: int
    typical_reply_seconds: int | None = None


class SupportMailboxRead(BaseModel):
    connected: bool
    address: str
    checked_at: datetime | None = None
    problem: str | None = None
    problem_since: datetime | None = None


class SupportDeskRead(BaseModel):
    people: list[SupportDeskPersonRead]
    #: Email only, over the last 30 days. Half of all replies were faster.
    typical_reply_seconds: int | None = None
    oldest_waiting_since: datetime | None = None
    mailbox: SupportMailboxRead


class SupportSavedReplyWrite(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5_000)]


class SupportSavedReplyRead(SupportSavedReplyWrite):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
