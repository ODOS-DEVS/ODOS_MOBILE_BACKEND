import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PAYOUT_SETTINGS_ID = "default"


class PayoutSettings(Base):
    """Who sends withdrawals by hand, and from which mobile money number."""

    __tablename__ = "payout_settings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=PAYOUT_SETTINGS_ID)
    payer_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Only the last digits: enough to recognise the number, useless to anyone else.
    number_ending: Mapped[str | None] = mapped_column(String(4), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
