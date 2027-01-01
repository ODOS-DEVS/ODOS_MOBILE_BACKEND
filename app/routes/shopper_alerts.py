"""One search across the site, saved searches, and price-drop alerts.

`/search/*` is public (a signed-in viewer may see members-only resources).
`/me/*` is scoped to the authenticated caller: no route takes a user id, so
there is nothing a client could change to read or edit someone else's rows,
and another shopper's saved-search id answers 404.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.core.rate_limit import RateLimitRule, client_ip, enforce_rate_limits
from app.models import Product, User
from app.schemas.shopper_alerts import (
    DidYouMeanRead,
    PriceAlertProduct,
    PriceAlertRead,
    PriceAlertStatusRead,
    SavedSearchCreate,
    SavedSearchRead,
    SavedSearchUpdate,
    SearchSuggestRead,
)
from app.services import shopper_alerts_service as alerts
from app.services.inventory_service import customer_visible_product_filters
from app.services.search_suggest_service import SUGGEST_GROUPS, did_you_mean_for, normalise_query, suggest

search_router = APIRouter(prefix="/search", tags=["search"])
me_router = APIRouter(prefix="/me", tags=["saved-searches", "price-alerts"])


def _limit_reads(request: Request, user: User | None) -> None:
    identifier = str(user.id) if user else client_ip(request)
    enforce_rate_limits([RateLimitRule("search-suggest", identifier, 120, 60)])


def _limit_writes(user: User) -> None:
    enforce_rate_limits([RateLimitRule("shopper-alerts-write", str(user.id), 30, 60)])


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------


@search_router.get("/suggest", response_model=SearchSuggestRead)
def get_search_suggestions(
    request: Request,
    q: str = Query(..., min_length=1, max_length=120),
    include: str | None = Query(
        default=None,
        max_length=80,
        description="Comma-separated groups: products,services,stores,categories,resources. Default: all.",
    ),
    limit: int = Query(default=5, ge=1, le=10),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_current_user),
):
    """Grouped type-ahead across the site, with a "did you mean" when the query
    finds very little. Only published resources appear, with the same
    members-only rule as the Resources library."""
    _limit_reads(request, current_user)
    groups = SUGGEST_GROUPS
    if include:
        asked = tuple(g for g in (part.strip().lower() for part in include.split(",")) if g in SUGGEST_GROUPS)
        groups = asked or SUGGEST_GROUPS
    return suggest(db, q, user=current_user, include=groups, limit=limit).as_dict()


@search_router.get("/did-you-mean", response_model=DidYouMeanRead)
def get_did_you_mean(
    request: Request,
    q: str = Query(..., min_length=1, max_length=120),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_current_user),
):
    """A corrected query, whatever the result count — for a results page that
    already knows it found nothing."""
    _limit_reads(request, current_user)
    return {"query": normalise_query(q), "did_you_mean": did_you_mean_for(db, q)}


# --------------------------------------------------------------------------
# Saved searches
# --------------------------------------------------------------------------


@me_router.get("/saved-searches", response_model=list[SavedSearchRead])
def get_saved_searches(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return alerts.list_saved_searches(db, current_user)


@me_router.post("/saved-searches", response_model=SavedSearchRead, status_code=status.HTTP_201_CREATED)
def post_saved_search(
    payload: SavedSearchCreate,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Idempotent: saving the same query and filters again returns the first
    save (200) rather than a duplicate."""
    _limit_writes(current_user)
    saved, created = alerts.create_saved_search(
        db,
        current_user,
        query=payload.query,
        scope=payload.scope,
        filters=payload.filters,
        name=payload.name,
        alerts_enabled=payload.alerts_enabled,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return saved


@me_router.patch("/saved-searches/{saved_search_id}", response_model=SavedSearchRead)
def patch_saved_search(
    saved_search_id: uuid.UUID,
    payload: SavedSearchUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    _limit_writes(current_user)
    return alerts.update_saved_search(
        db, current_user, saved_search_id, name=payload.name, alerts_enabled=payload.alerts_enabled
    )


@me_router.delete("/saved-searches/{saved_search_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_saved_search(
    saved_search_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    _limit_writes(current_user)
    alerts.delete_saved_search(db, current_user, saved_search_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------
# Price alerts
# --------------------------------------------------------------------------


def _alert_read(alert, product: Product, current_price: float | None, available: bool) -> PriceAlertRead:
    return PriceAlertRead(
        product_id=alert.product_id,
        active=alert.is_active,
        price_at_subscription=float(alert.price_at_subscription),
        current_price=current_price,
        last_notified_price=float(alert.last_notified_price) if alert.last_notified_price is not None else None,
        last_notified_at=alert.last_notified_at,
        created_at=alert.created_at,
        product=PriceAlertProduct(
            id=product.id,
            title=product.title,
            image_url=product.image_url or ((product.image_urls or [None])[0]),
            store_id=product.store_id,
            available=available,
        ),
    )


@me_router.get("/price-alerts", response_model=list[PriceAlertRead])
def get_price_alerts(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    rows = alerts.list_price_alerts(db, current_user)
    ids = [product.id for _, product, _ in rows]
    visible = (
        set(db.scalars(select(Product.id).where(Product.id.in_(ids), customer_visible_product_filters())))
        if ids
        else set()
    )
    return [_alert_read(alert, product, price, product.id in visible) for alert, product, price in rows]


@me_router.get("/price-alerts/{product_id}", response_model=PriceAlertStatusRead)
def get_price_alert_status(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Whether the caller watches this product. Never 404s, so a product page
    can ask without first knowing the answer."""
    alert = alerts.get_price_alert(db, current_user, product_id)
    if alert is None or not alert.is_active:
        return PriceAlertStatusRead(product_id=product_id, active=False)
    return PriceAlertStatusRead(
        product_id=product_id, active=True, price_at_subscription=float(alert.price_at_subscription)
    )


@me_router.put("/price-alerts/{product_id}", response_model=PriceAlertRead)
def put_price_alert(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Turn on "tell me if the price drops". Idempotent; the reference price is
    today's effective price, read on the server."""
    _limit_writes(current_user)
    alert, product, price = alerts.subscribe_price_alert(db, current_user, product_id)
    return _alert_read(alert, product, price, True)


@me_router.delete("/price-alerts/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_price_alert(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Removing an alert that does not exist succeeds: the end state is the same."""
    _limit_writes(current_user)
    alerts.unsubscribe_price_alert(db, current_user, product_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
