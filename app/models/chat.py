import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

# Imported for type checking only. SQLAlchemy resolves these relationship
# targets from the string annotations at mapper-configuration time, so a
# runtime import would be both unnecessary and circular. Declaring them here
# gives type checkers and editors the real types without that cost.

if TYPE_CHECKING:
    from app.models.catalog import Store
    from app.models.user import User


class ChatThreadType(str, enum.Enum):
    STORE = "store"
    SUPPORT = "support"


class SupportChatStatus(str, enum.Enum):
    WAITING_ON_ADMIN = "waiting_on_admin"
    WAITING_ON_CUSTOMER = "waiting_on_customer"
    RESOLVED = "resolved"


class ChatThread(Base):
    __tablename__ = "chat_threads"
    __table_args__ = (
        UniqueConstraint(
            "customer_user_id",
            "store_id",
            "thread_type",
            name="uq_chat_threads_customer_store_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    customer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    vendor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    store_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    thread_type: Mapped[ChatThreadType] = mapped_column(
        Enum(
            ChatThreadType,
            name="chat_thread_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        default=ChatThreadType.STORE,
        server_default=ChatThreadType.STORE.value,
        nullable=False,
        index=True,
    )
    subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_id: Mapped[str | None] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="SET NULL"),
        nullable=True,
    )
    product_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: The service this conversation is about, mirroring the product columns
    #: above. A shopper could already say "I'm asking about this item"; someone
    #: asking a plumber about a specific job could not, so an enquiry arrived
    #: as a bare message and the provider had to ask what it was regarding.
    #:
    #: Title and image are denormalised for the same reason the product ones
    #: are: a thread must still read correctly after the listing is renamed,
    #: paused or deleted, and the FK goes to NULL rather than taking the
    #: conversation with it.
    service_id: Mapped[str | None] = mapped_column(
        String(100),
        ForeignKey("services.id", ondelete="SET NULL"),
        nullable=True,
    )
    service_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    service_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    support_status: Mapped[SupportChatStatus | None] = mapped_column(
        Enum(
            SupportChatStatus,
            name="support_chat_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=True,
        index=True,
    )
    assigned_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assigned_admin_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_message_text: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    customer_user: Mapped["User"] = relationship(
        foreign_keys=[customer_user_id],
        back_populates="customer_chat_threads",
    )
    vendor_user: Mapped["User"] = relationship(
        foreign_keys=[vendor_user_id],
        back_populates="vendor_chat_threads",
    )
    assigned_admin_user: Mapped["User | None"] = relationship(
        foreign_keys=[assigned_admin_user_id],
    )
    store: Mapped["Store"] = relationship()
    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="ChatMessage.created_at.asc()",
    )


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chat_threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sender_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    attachment_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    attachment_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    attachment_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attachment_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Set when this message *is* an offer card. The card renders from the offer
    #: row, not from `body`, so what the card says can never drift from the
    #: state machine behind it.
    negotiation_offer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("negotiation_offers.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_read: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    thread: Mapped["ChatThread"] = relationship(back_populates="messages")
    sender_user: Mapped["User"] = relationship(
        foreign_keys=[sender_user_id],
        back_populates="sent_chat_messages",
    )
    recipient_user: Mapped["User"] = relationship(
        foreign_keys=[recipient_user_id],
        back_populates="received_chat_messages",
    )
