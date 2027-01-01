from datetime import datetime

from pydantic import BaseModel, Field, field_validator, model_validator


class DistanceBand(BaseModel):
    up_to_km: float = Field(gt=0, le=100)
    day: float = Field(ge=0, le=1000)
    fast: float = Field(ge=0, le=1000)


class AdminDeliverySettingsRead(BaseModel):
    free_shipping_threshold: float
    economy_fee: float
    express_fee: float
    same_day_fee: float
    same_day_cutoff_hour: int
    same_day_regions: list[str]
    economy_enabled: bool
    express_enabled: bool
    same_day_enabled: bool
    economy_title: str
    economy_eta: str
    express_title: str
    express_eta: str
    same_day_title: str
    same_day_eta: str
    distance_pricing: bool
    distance_bands: list[DistanceBand]
    extra_shop_fee: float
    day_cutoff_hour: int
    odos_free_delivery: bool
    collect_enabled: bool
    updated_at: datetime


class AdminDeliverySettingsUpdate(BaseModel):
    free_shipping_threshold: float = Field(ge=0)
    economy_fee: float = Field(ge=0)
    express_fee: float = Field(ge=0)
    same_day_fee: float = Field(ge=0)
    same_day_cutoff_hour: int = Field(ge=0, le=23)
    same_day_regions_text: str = Field(default="", max_length=4000)
    economy_enabled: bool = True
    express_enabled: bool = True
    same_day_enabled: bool = True
    economy_title: str = Field(min_length=1, max_length=80)
    economy_eta: str = Field(min_length=1, max_length=80)
    express_title: str = Field(min_length=1, max_length=80)
    express_eta: str = Field(min_length=1, max_length=80)
    same_day_title: str = Field(min_length=1, max_length=80)
    same_day_eta: str = Field(min_length=1, max_length=80)

    # Prices by distance. Left out (an older admin page), they stay as they are.
    distance_pricing: bool | None = None
    distance_bands: list[DistanceBand] | None = Field(default=None, min_length=1, max_length=8)
    extra_shop_fee: float | None = Field(default=None, ge=0, le=100)
    day_cutoff_hour: int | None = Field(default=None, ge=6, le=16)
    odos_free_delivery: bool | None = None
    collect_enabled: bool | None = None

    @field_validator("distance_bands")
    @classmethod
    def bands_must_climb(cls, bands: list[DistanceBand] | None) -> list[DistanceBand] | None:
        for near, far in zip(bands or [], (bands or [])[1:], strict=False):
            if far.up_to_km <= near.up_to_km:
                raise ValueError("Each distance must be longer than the one before it.")
            if far.day < near.day or far.fast < near.fast:
                raise ValueError(f"Up to {far.up_to_km:g} km can't cost less than up to {near.up_to_km:g} km.")
        if any(band.fast < band.day for band in bands or []):
            raise ValueError("Fast delivery can't cost less than day delivery.")
        return bands

    @model_validator(mode="after")
    def tiers_must_climb(self) -> "AdminDeliverySettingsUpdate":
        """The platform defaults are a ladder, and every shop inherits them.

        An inverted default is worse than an inverted shop rate: it misprices
        every store that has not overridden the tier, and because a vendor's
        effective rate falls back to these numbers, it also blocks those shops
        from saving their own rates until the default is fixed.
        """
        ladder = (
            ("Economy", self.economy_fee),
            ("Express", self.express_fee),
            ("Same-day", self.same_day_fee),
        )
        for (slower, slower_fee), (faster, faster_fee) in zip(ladder, ladder[1:], strict=False):
            if faster_fee < slower_fee:
                raise ValueError(
                    f"{faster} can't cost less than {slower} "
                    f"(GH₵{faster_fee:.2f} against GH₵{slower_fee:.2f})."
                )
        return self

    @field_validator(
        "economy_title",
        "economy_eta",
        "express_title",
        "express_eta",
        "same_day_title",
        "same_day_eta",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value
