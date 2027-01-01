import uuid

from pydantic import BaseModel, Field, field_validator


class PayoutSenderCandidate(BaseModel):
    id: uuid.UUID
    name: str
    email: str


class PayoutSenderRead(BaseModel):
    """Who sends withdrawals by hand. No payer: anyone who may process payouts."""

    payer_id: uuid.UUID | None = None
    payer_name: str | None = None
    number_ending: str | None = None
    is_you: bool = False
    #: Whether shops can be paid automatically through Paystack.
    automatic_ready: bool = False
    can_edit: bool = False
    #: Who could be chosen; only filled for someone who may choose.
    candidates: list[PayoutSenderCandidate] = []


class PayoutSenderUpdate(BaseModel):
    payer_id: uuid.UUID | None
    number_ending: str | None = Field(default=None, pattern=r"^[0-9]{2,4}$")

    @field_validator("number_ending", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        return (value.strip() or None) if isinstance(value, str) else value
