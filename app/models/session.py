"""Sign-ins that were ended before they ran out.

An access token is good until it expires, so signing out has to be written down
somewhere the server looks on every request. One row per sign-in that was ended,
kept only until that token would have expired anyway.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class EndedSession(Base):
    __tablename__ = "ended_sessions"

    #: security.session_key: which sign-in this was, never the token itself.
    session_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ended_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
