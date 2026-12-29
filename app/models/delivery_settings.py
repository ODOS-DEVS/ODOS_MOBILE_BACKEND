from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, String, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

DELIVERY_SETTINGS_ID = "default"


class DeliverySettings(Base):
    __tablename__ = "delivery_settings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=DELIVERY_SETTINGS_ID)
    free_shipping_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=299.0)
    economy_fee: Mapped[float] = mapped_column(Float, nullable=False, default=19.0)
    express_fee: Mapped[float] = mapped_column(Float, nullable=False, default=29.0)
    same_day_fee: Mapped[float] = mapped_column(Float, nullable=False, default=49.0)
    same_day_cutoff_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=14)
    same_day_regions: Mapped[list[str]] = mapped_column(
        ARRAY(String(80)),
        nullable=False,
        default=list,
    )
    economy_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    express_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    same_day_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    economy_title: Mapped[str] = mapped_column(String(80), nullable=False, default="Standard delivery")
    economy_eta: Mapped[str] = mapped_column(String(80), nullable=False, default="3–5 business days")
    express_title: Mapped[str] = mapped_column(String(80), nullable=False, default="Express delivery")
    express_eta: Mapped[str] = mapped_column(String(80), nullable=False, default="1–2 business days")
    same_day_title: Mapped[str] = mapped_column(String(80), nullable=False, default="Same-day delivery")
    same_day_eta: Mapped[str] = mapped_column(String(80), nullable=False, default="Today")
    # --- Prices by distance (app/services/distance_pricing.py) --------------
    distance_pricing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    #: [{"up_to_km": 3, "day": 12, "fast": 18}, ...], nearest first.
    distance_bands: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    extra_shop_fee: Mapped[float] = mapped_column(Float, nullable=False, default=6.0, server_default="6")
    #: Orders placed and packed by this hour go out the same day.
    day_cutoff_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=12, server_default="12")
    #: Whether ODOS itself gives delivery away over free_shipping_threshold.
    odos_free_delivery: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    collect_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
