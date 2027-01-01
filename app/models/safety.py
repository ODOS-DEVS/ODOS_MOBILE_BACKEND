"""Reports of things people posted, and who has blocked whom."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class UserBlock(Base):
    """One person doesn't want to hear from another.

    Held between two people, not two chats: a shop is spoken for by its owner,
    and somebody who was blocked shouldn't get through by another door.
    """

    __tablename__ = "user_blocks"
    __table_args__ = (
        UniqueConstraint("blocker_user_id", "blocked_user_id", name="uq_user_blocks_pair"),
        CheckConstraint("blocker_user_id <> blocked_user_id", name="ck_user_blocks_not_self"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    blocker_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    blocked_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: How the blocker knows them: shop | shopper | reviewer. Decides the name
    #: shown back, so a blocked reviewer is never named in full.
    known_as: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The shop that was blocked, for its name.
    store_id: Mapped[str | None] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContentReport(Base):
    __tablename__ = "content_reports"
    __table_args__ = (
        # One open report per person per thing.
        Index(
            "uq_content_reports_open",
            "reporter_user_id",
            "target_type",
            "target_id",
            unique=True,
            postgresql_where="status = 'open'",
        ),
        Index("ix_content_reports_status_created", "status", "created_at"),
        Index("ix_content_reports_target", "target_type", "target_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reporter_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: chat_message | chat_thread | review | service_review | store | product
    target_type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: Not a foreign key: the thing may be deleted, the report must not be.
    target_id: Mapped[str] = mapped_column(String(100), nullable=False)
    reported_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    store_id: Mapped[str | None] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str] = mapped_column(String(30), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: The content as it read when reported. Holds no names: those come from the
    #: accounts, so a deleted account isn't still named here.
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: open | dismissed | hidden | handled
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", server_default="open")
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
