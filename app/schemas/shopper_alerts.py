import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.catalog import ProductRead


class SearchSuggestRead(BaseModel):
    query: str
    products: list[ProductRead] = Field(default_factory=list)
    services: list[dict[str, Any]] = Field(default_factory=list)
    stores: list[dict[str, Any]] = Field(default_factory=list)
    categories: list[dict[str, Any]] = Field(default_factory=list)
    resources: list[dict[str, Any]] = Field(default_factory=list)
    #: How many rows came back across the groups asked for.
    total: int = 0
    #: A corrected query, offered only when the original found very little.
    did_you_mean: str | None = None


class DidYouMeanRead(BaseModel):
    query: str
    did_you_mean: str | None = None


class SavedSearchCreate(BaseModel):
    query: str | None = Field(default=None, max_length=120)
    scope: Literal["products", "services"] = "products"
    filters: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    name: str | None = Field(default=None, max_length=80)
    alerts_enabled: bool = True


class SavedSearchUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    alerts_enabled: bool | None = None


class SavedSearchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str | None = None
    query: str
    scope: str
    filters: dict[str, str] = Field(default_factory=dict)
    alerts_enabled: bool
    last_notified_at: datetime | None = None
    created_at: datetime


class PriceAlertProduct(BaseModel):
    id: str
    title: str
    image_url: str | None = None
    store_id: str | None = None
    #: False once the product is hidden, out of stock or its shop closed:
    #: the alert stays, but no notice is sent while it cannot be bought.
    available: bool = True


class PriceAlertRead(BaseModel):
    product_id: str
    active: bool
    price_at_subscription: float
    current_price: float | None = None
    last_notified_price: float | None = None
    last_notified_at: datetime | None = None
    created_at: datetime
    product: PriceAlertProduct | None = None


class PriceAlertStatusRead(BaseModel):
    product_id: str
    active: bool
    price_at_subscription: float | None = None
