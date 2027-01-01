import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

ReportTarget = Literal["chat_message", "chat_thread", "review", "service_review", "store", "product", "service"]
ReportReason = Literal[
    "rude", "scam", "sexual_or_violent", "misleading", "not_allowed", "private_details", "spam", "other"
]


class ReportCreate(BaseModel):
    target_type: ReportTarget
    target_id: str = Field(min_length=1, max_length=100)
    reason: ReportReason
    note: str | None = Field(default=None, max_length=500)

    @field_validator("note", mode="before")
    @classmethod
    def strip_note(cls, value: str | None) -> str | None:
        return (value.strip() or None) if isinstance(value, str) else value


class ReportReceived(BaseModel):
    message: str = "Thanks, we'll look at it."


class BlockCreate(BaseModel):
    """Who to block, named by where they were met. No account id is ever asked
    for, because reviews don't give one away."""

    source: Literal["chat_thread", "review", "service_review"]
    source_id: uuid.UUID


class BlockRead(BaseModel):
    id: uuid.UUID
    known_as: Literal["shop", "shopper", "reviewer"]
    name: str
    created_at: datetime


class AdminReportRead(BaseModel):
    id: uuid.UUID
    target_type: ReportTarget
    target_id: str
    reason: ReportReason
    note: str | None = None
    snapshot: dict[str, Any]
    status: Literal["open", "dismissed", "hidden", "handled"]
    reporter_user_id: uuid.UUID
    reporter_name: str
    reported_user_id: uuid.UUID | None = None
    reported_user_name: str | None = None
    store_id: str | None = None
    store_name: str | None = None
    #: Open reports about this same thing, this one included.
    open_reports: int = 0
    resolved_by_name: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime


class AdminReportResolve(BaseModel):
    #: "handled" is for when the answer was elsewhere, such as a suspension.
    action: Literal["dismiss", "hide", "handled", "restore"]


class AdminReportCount(BaseModel):
    open: int
