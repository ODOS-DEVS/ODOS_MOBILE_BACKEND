import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatThreadEnsurePayload(BaseModel):
    product_id: str | None = Field(default=None, min_length=1, max_length=100)
    product_title: str | None = Field(default=None, min_length=1, max_length=255)
    product_image_url: str | None = Field(default=None, max_length=500)
    #: What a service enquiry is about. Optional and additive: a client that
    #: only ever opens product chats -- the shipped mobile app -- is unchanged.
    service_id: str | None = Field(default=None, min_length=1, max_length=100)
    service_title: str | None = Field(default=None, min_length=1, max_length=255)
    service_image_url: str | None = Field(default=None, max_length=500)

    @field_validator(
        "product_id",
        "product_title",
        "product_image_url",
        "service_id",
        "service_title",
        "service_image_url",
        mode="before",
    )
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned = value.strip()
        return cleaned or None


class SupportChatThreadEnsurePayload(BaseModel):
    subject: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator("subject", mode="before")
    @classmethod
    def strip_subject(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned = value.strip()
        return cleaned or None


class SupportChatStatusUpdate(BaseModel):
    status: str = Field(pattern="^(waiting_on_admin|waiting_on_customer|resolved)$")


class SupportAssignPayload(BaseModel):
    admin_user_id: uuid.UUID


class ChatStoreSummaryRead(BaseModel):
    id: str
    title: str
    image_key: str | None = None
    image_url: str | None = None


class ChatProductSummaryRead(BaseModel):
    id: str | None = None
    title: str | None = None
    image_url: str | None = None


class ChatServiceSummaryRead(BaseModel):
    """The listing an enquiry is about.

    Title and image come off the thread, not the live service row, so the
    conversation still reads correctly after the provider renames or removes
    the listing -- the same reason the product summary works this way.
    """

    id: str | None = None
    title: str | None = None
    image_url: str | None = None


class ChatCounterpartRead(BaseModel):
    user_id: uuid.UUID
    name: str
    avatar_url: str | None = None
    role: str


class ChatThreadRead(BaseModel):
    id: uuid.UUID
    customer_user_id: uuid.UUID
    vendor_user_id: uuid.UUID
    thread_type: str = "store"
    store: ChatStoreSummaryRead
    counterpart: ChatCounterpartRead
    subject: str | None = None
    product: ChatProductSummaryRead | None = None
    #: The service this conversation is about. Null on a product conversation
    #: and on every thread that predates service enquiries.
    service: ChatServiceSummaryRead | None = None
    support_status: str | None = None
    assigned_admin_user_id: uuid.UUID | None = None
    assigned_admin_name: str | None = None
    assigned_admin_at: datetime | None = None
    resolved_at: datetime | None = None
    last_message_text: str | None = None
    last_message_at: datetime | None = None
    unread_count: int = 0
    #: False once either side has blocked the other.
    can_message: bool = True
    #: The reader's own block, for Unblock. Null when it was the other side:
    #: they are told only that messages can't be sent.
    my_block_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatMessageRead(BaseModel):
    id: uuid.UUID
    thread_id: uuid.UUID
    sender_user_id: uuid.UUID
    recipient_user_id: uuid.UUID
    sender_role: str
    body: str
    attachment_url: str | None = None
    attachment_type: str | None = None
    attachment_name: str | None = None
    attachment_duration_seconds: int | None = None
    is_read: bool
    read_at: datetime | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
