"""Email written to ODOS support, answered from the admin.

Kept apart from chat: a chat belongs to an account and a shop, while anybody
with an email address can write here, with or without an ODOS account.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.user import User

#: The same three states a support chat moves through.
WAITING_ON_ADMIN = "waiting_on_admin"
WAITING_ON_CUSTOMER = "waiting_on_customer"
RESOLVED = "resolved"

#: Why a conversation is kept off the queue. It is listed on its own, never dropped.
SPAM = "spam"
AUTOMATIC = "automatic"

INBOUND = "in"
OUTBOUND = "out"

#: How far one of our replies got. UNCONFIRMED: the connection broke after the
#: email was handed over, so the customer may or may not have it.
SENDING = "sending"
SENT = "sent"
FAILED = "failed"
UNCONFIRMED = "unconfirmed"


class SupportEmailThread(Base):
    __tablename__ = "support_email_threads"
    __table_args__ = (Index("ix_support_email_threads_queue", "set_aside", "status", "last_message_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subject: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    customer_email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    customer_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    customer_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=WAITING_ON_ADMIN)
    set_aside: Mapped[str | None] = mapped_column(String(12), nullable=True)
    assigned_admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    assigned_admin_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the customer started waiting: the first email we have not answered.
    waiting_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unread_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Grows with every message. What an answer was written against, whatever order emails arrive in.
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_message_text: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    customer: Mapped[User | None] = relationship(foreign_keys=[customer_user_id])
    assigned_admin: Mapped[User | None] = relationship(foreign_keys=[assigned_admin_user_id])
    messages: Mapped[list[SupportEmailMessage]] = relationship(
        back_populates="thread", order_by="SupportEmailMessage.sent_at", cascade="all, delete-orphan"
    )


class SupportEmailMessage(Base):
    __tablename__ = "support_email_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("support_email_threads.id", ondelete="CASCADE"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    #: The email's own Message-ID. Unique, so reading the mailbox twice stores it once.
    message_id: Mapped[str] = mapped_column(String(998), nullable=False, unique=True)
    references: Mapped[list[str]] = mapped_column("reference_ids", JSONB, nullable=False, default=list)
    from_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    from_email: Mapped[str] = mapped_column(String(320), nullable=False)
    #: Where answers were asked to go, when that is not the sender.
    reply_to: Mapped[str | None] = mapped_column(String(320), nullable=True)
    copied_to: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The earlier emails repeated underneath, kept apart so a short answer reads short.
    quoted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Whether the mail service confirmed the sender's address. None: it did not say.
    sender_confirmed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: Gmail has it in Spam.
    in_spam: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: Who at ODOS wrote it. Empty on a reply sent from Gmail itself.
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    delivery: Mapped[str | None] = mapped_column(String(12), nullable=True)
    delivery_problem: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: Made by the page for each reply, so pressing Send twice sends once.
    client_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    #: How long the customer had waited when this reply was sent.
    answered_after_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    thread: Mapped[SupportEmailThread] = relationship(back_populates="messages")
    author: Mapped[User | None] = relationship(foreign_keys=[author_user_id])
    attachments: Mapped[list[SupportEmailAttachment]] = relationship(
        back_populates="message", order_by="SupportEmailAttachment.position", cascade="all, delete-orphan"
    )


class SupportEmailAttachment(Base):
    __tablename__ = "support_email_attachments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("support_email_messages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Private storage key, never a link. Empty when the file was left in Gmail.
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True)

    message: Mapped[SupportEmailMessage] = relationship(back_populates="attachments")


class SupportSavedReply(Base):
    """A reply the team keeps to use again, in chats and emails."""

    __tablename__ = "support_saved_replies"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(80), nullable=False)
    #: {name} stands for the customer's first name.
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SupportMailboxFolder(Base):
    """How far the support mailbox has been read, and whether it still can be."""

    __tablename__ = "support_mailbox_folders"

    name: Mapped[str] = mapped_column(String(12), primary_key=True)
    uid_validity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_uid: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    #: An email that keeps failing, and how often it has been tried.
    stuck_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    stuck_tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    problem: Mapped[str | None] = mapped_column(String(300), nullable=True)
    problem_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
