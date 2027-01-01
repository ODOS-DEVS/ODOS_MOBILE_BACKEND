"""Saved searches and price-drop alerts.

What a shopper can rely on
--------------------------
* **Price drops.** A notice when a watched product's *effective* price (sale,
  flash and campaign prices included — what checkout would charge) falls below
  the price they saw when they asked, and below the last drop we already told
  them about. The same drop is never announced twice, one product is announced
  at most once per `PRICE_ALERT_COOLDOWN`, and one shopper receives at most
  `PRICE_ALERTS_PER_USER_PER_DAY` such notices a day.
* **Saved searches.** At most one "new results" notice a day per saved search,
  about items created since we last looked, and at most
  `SAVED_SEARCH_NOTICES_PER_USER_PER_DAY` across all of a shopper's searches.

Channels
--------
Every notice is an in-app notification through `create_notification_event`
(the bell, the realtime socket). Push is attempted only when the shopper has
a device registered and `allow_notifications` on. Nothing here sends email or
SMS.

When it runs
------------
`process_price_alerts` runs right after a product changes (vendor or admin
edit, inventory price update — see `notify_price_drop_for_product`) and on a
schedule, which also catches prices that change without a write: a sale or
flash window opening, a campaign going live. `process_saved_search_alerts` runs
on the schedule only. Both re-read state and act only on rows still due, so a
re-run is harmless (the Celery jobs require that).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, object_session

from app.models import NotificationEvent, Product, Service, Store, User
from app.models.shopper_alerts import SAVED_SEARCH_SCOPES, PriceAlert, SavedSearch
from app.services.finance_math import round_money
from app.services.inventory_service import customer_visible_product_filters
from app.services.money_text import cedis

logger = logging.getLogger(__name__)

PRICE_DROP_KIND = "price_drop"
SAVED_SEARCH_KIND = "saved_search_results"

MAX_SAVED_SEARCHES = 25
MAX_PRICE_ALERTS = 100
PRICE_ALERT_COOLDOWN = timedelta(hours=12)
PRICE_ALERTS_PER_USER_PER_DAY = 10
SAVED_SEARCH_INTERVAL = timedelta(days=1)
SAVED_SEARCH_NOTICES_PER_USER_PER_DAY = 5
SAVED_SEARCH_BATCH = 500
#: Ignore sub-pesewa noise from float arithmetic.
EPSILON = 0.005

#: Filter keys a saved search may carry, per scope. Anything else is dropped,
#: so the column never fills with whatever a client chose to send.
ALLOWED_FILTERS: dict[str, tuple[str, ...]] = {
    "products": ("category", "subcategory", "store", "tag", "free", "sort", "min_price", "max_price"),
    "services": ("category_id", "city", "min_price", "max_price", "min_rating", "sort"),
}


def utcnow() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------
# Effective price
# --------------------------------------------------------------------------


def effective_prices(db: Session, products: list[Product], now: datetime | None = None) -> dict[str, float]:
    """What checkout would charge for each product right now."""
    from app.services.pricing_service import (
        get_campaign_price_map,
        get_flash_sale_context_map,
        resolve_effective_product_price,
    )

    if not products:
        return {}
    now = now or utcnow()
    ids = [p.id for p in products]
    flash = get_flash_sale_context_map(db, ids, now=now)
    campaigns = get_campaign_price_map(db, ids, now=now)
    return {
        p.id: round_money(
            resolve_effective_product_price(
                p, flash_context=flash.get(p.id), campaign_context=campaigns.get(p.id), now=now
            ).sale_price
        )
        for p in products
    }


def _visible_product(db: Session, product_id: str) -> Product | None:
    return db.scalar(select(Product).where(Product.id == product_id, customer_visible_product_filters()))


# --------------------------------------------------------------------------
# Notifying
# --------------------------------------------------------------------------


def _notify(
    db: Session,
    user: User,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str,
    route_type: str,
    route_target_id: str,
    image_url: str | None = None,
) -> NotificationEvent:
    from app.controllers.notification_controller import create_notification_event
    from app.services.push_service import build_push_data, send_expo_push_notification

    event = create_notification_event(
        db,
        user,
        kind=kind,
        title=title[:160],
        body=body[:500],
        icon=icon,
        accent="success" if kind == PRICE_DROP_KIND else "neutral",
        action_label="View",
        route_type=route_type,
        route_target_id=route_target_id[:120],
        image_url=image_url,
    )
    if user.expo_push_token and user.allow_notifications:
        try:
            send_expo_push_notification(
                user=user,
                title=title,
                body=body,
                data=build_push_data(
                    push_type=kind,
                    route_type=route_type,
                    route_target_id=route_target_id,
                    notification_event=event,
                ),
            )
        except Exception:  # noqa: BLE001 - the in-app notice already exists
            logger.exception("Push failed for %s to user %s", kind, user.id)
    return event


def _sent_today(db: Session, user_id, kind: str, now: datetime) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(NotificationEvent)
            .where(
                NotificationEvent.user_id == user_id,
                NotificationEvent.kind == kind,
                NotificationEvent.created_at >= now - timedelta(days=1),
            )
        )
        or 0
    )


# --------------------------------------------------------------------------
# Price alerts
# --------------------------------------------------------------------------


def list_price_alerts(db: Session, user: User) -> list[tuple[PriceAlert, Product, float | None]]:
    rows = db.execute(
        select(PriceAlert, Product)
        .join(Product, Product.id == PriceAlert.product_id)
        .where(PriceAlert.user_id == user.id)
        .order_by(PriceAlert.created_at.desc())
    ).all()
    prices = effective_prices(db, [product for _, product in rows])
    return [(alert, product, prices.get(product.id)) for alert, product in rows]


def get_price_alert(db: Session, user: User, product_id: str) -> PriceAlert | None:
    return db.scalar(
        select(PriceAlert).where(PriceAlert.user_id == user.id, PriceAlert.product_id == product_id)
    )


def subscribe_price_alert(db: Session, user: User, product_id: str) -> tuple[PriceAlert, Product, float]:
    """Idempotent. The price is read here, never taken from the client: a
    shopper cannot arm an alert at a price nobody offered."""
    product = _visible_product(db, product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That product was not found.")
    price = effective_prices(db, [product])[product.id]

    alert = get_price_alert(db, user, product_id)
    if alert is None:
        count = db.scalar(select(func.count()).select_from(PriceAlert).where(PriceAlert.user_id == user.id))
        if (count or 0) >= MAX_PRICE_ALERTS:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"You can watch up to {MAX_PRICE_ALERTS} prices. Turn one off to add another.",
            )
        alert = PriceAlert(user_id=user.id, product_id=product_id, price_at_subscription=price)
        db.add(alert)
    elif not alert.is_active:
        # Re-arming starts again from today's price.
        alert.is_active = True
        alert.price_at_subscription = price
        alert.last_notified_price = None
        alert.last_notified_at = None
    db.commit()
    db.refresh(alert)
    return alert, product, price


def unsubscribe_price_alert(db: Session, user: User, product_id: str) -> None:
    alert = get_price_alert(db, user, product_id)
    if alert is not None:
        db.delete(alert)
        db.commit()


def _price_threshold(alert: PriceAlert) -> float:
    threshold = float(alert.price_at_subscription)
    if alert.last_notified_price is not None:
        threshold = min(threshold, float(alert.last_notified_price))
    return threshold


def process_price_alerts(
    db: Session,
    *,
    product_ids: list[str] | None = None,
    now: datetime | None = None,
) -> int:
    """Send any price-drop notices that are due. Returns how many were sent.

    Flushes but does not commit; the caller owns the transaction.
    """
    now = now or utcnow()
    statement = (
        select(PriceAlert, Product, User)
        .join(Product, Product.id == PriceAlert.product_id)
        .join(User, User.id == PriceAlert.user_id)
        .where(PriceAlert.is_active.is_(True), customer_visible_product_filters())
    )
    if product_ids is not None:
        if not product_ids:
            return 0
        statement = statement.where(PriceAlert.product_id.in_(product_ids))
    rows = db.execute(statement.order_by(PriceAlert.product_id)).all()
    if not rows:
        return 0

    prices = effective_prices(db, list({product.id: product for _, product, _ in rows}.values()), now)
    sent_today: dict = {}
    sent = 0
    for alert, product, user in rows:
        price = prices.get(product.id)
        if price is None or price >= _price_threshold(alert) - EPSILON:
            continue
        if alert.last_notified_at is not None and now - alert.last_notified_at < PRICE_ALERT_COOLDOWN:
            continue
        if user.id not in sent_today:
            sent_today[user.id] = _sent_today(db, user.id, PRICE_DROP_KIND, now)
        if sent_today[user.id] >= PRICE_ALERTS_PER_USER_PER_DAY:
            continue

        was = float(alert.price_at_subscription)
        _notify(
            db,
            user,
            kind=PRICE_DROP_KIND,
            title="Price drop",
            body=f"{product.title} is now {cedis(price)}, down from {cedis(was)}.",
            icon="pricetag-outline",
            route_type="product",
            route_target_id=product.id,
            image_url=product.image_url,
        )
        alert.last_notified_price = price
        alert.last_notified_at = now
        sent_today[user.id] += 1
        sent += 1
    db.flush()
    return sent


def notify_price_drop(db: Session, product_id: str) -> None:
    """Hook for code that has just COMMITTED a change to a product's price.

    Cheap when nobody watches the product (one indexed EXISTS). Never raises:
    a vendor's edit must not fail because a notification could not be written.
    Call it only after the caller's commit — it commits its own notices.
    """
    try:
        watched = db.scalar(
            select(exists().where(PriceAlert.product_id == product_id, PriceAlert.is_active.is_(True)))
        )
        if not watched:
            return
        with db.begin_nested():
            sent = process_price_alerts(db, product_ids=[product_id])
        if sent:
            db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Price alert check failed for product %s", product_id)


def notify_price_drop_for_product(product: Product) -> None:
    """`notify_price_drop` using the product's own session."""
    db = object_session(product)
    if db is not None:
        notify_price_drop(db, product.id)


def run_price_alerts() -> str:
    """Scheduled entry point: its own session, every active alert."""
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        sent = process_price_alerts(db)
        db.commit()
        return f"price alerts sent: {sent}"
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# --------------------------------------------------------------------------
# Saved searches
# --------------------------------------------------------------------------


def clean_filters(scope: str, filters: dict | None) -> dict[str, str]:
    allowed = ALLOWED_FILTERS.get(scope, ())
    cleaned: dict[str, str] = {}
    for key, value in (filters or {}).items():
        if key not in allowed or value is None:
            continue
        text = str(value).strip()[:120]
        if not text:
            continue
        if key in {"min_price", "max_price", "min_rating"}:
            try:
                number = float(text)
            except ValueError:
                continue
            if number < 0:
                continue
            text = f"{number:g}"
        cleaned[key] = text
    return dict(sorted(cleaned.items()))


def normalise_search_query(query: str | None) -> str:
    return " ".join((query or "").split())[:120]


def saved_search_key(scope: str, query: str, filters: dict[str, str]) -> str:
    payload = json.dumps(
        {"s": scope, "q": normalise_search_query(query).lower(), "f": filters}, sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def list_saved_searches(db: Session, user: User) -> list[SavedSearch]:
    return list(
        db.scalars(
            select(SavedSearch).where(SavedSearch.user_id == user.id).order_by(SavedSearch.created_at.desc())
        )
    )


def _owned_saved_search(db: Session, user: User, saved_search_id) -> SavedSearch:
    saved = db.scalar(
        select(SavedSearch).where(SavedSearch.id == saved_search_id, SavedSearch.user_id == user.id)
    )
    if saved is None:
        # 404 for someone else's id too: existence is not ours to confirm.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That saved search was not found.")
    return saved


def create_saved_search(
    db: Session,
    user: User,
    *,
    query: str | None,
    scope: str = "products",
    filters: dict | None = None,
    name: str | None = None,
    alerts_enabled: bool = True,
) -> tuple[SavedSearch, bool]:
    """Idempotent on (query, scope, filters). Returns (row, created)."""
    if scope not in SAVED_SEARCH_SCOPES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown search scope.")
    q = normalise_search_query(query)
    cleaned = clean_filters(scope, filters)
    if not q and not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Type something to search for, or pick a filter, before saving.",
        )
    key = saved_search_key(scope, q, cleaned)
    existing = db.scalar(
        select(SavedSearch).where(SavedSearch.user_id == user.id, SavedSearch.query_key == key)
    )
    if existing is not None:
        if alerts_enabled and not existing.alerts_enabled:
            existing.alerts_enabled = True
            existing.last_checked_at = utcnow()
            db.commit()
            db.refresh(existing)
        return existing, False

    count = db.scalar(select(func.count()).select_from(SavedSearch).where(SavedSearch.user_id == user.id))
    if (count or 0) >= MAX_SAVED_SEARCHES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You can keep up to {MAX_SAVED_SEARCHES} saved searches. Delete one to save another.",
        )
    saved = SavedSearch(
        user_id=user.id,
        name=(name or "").strip()[:80] or None,
        query=q,
        scope=scope,
        filters=cleaned,
        query_key=key,
        alerts_enabled=alerts_enabled,
        last_checked_at=utcnow(),
    )
    db.add(saved)
    db.commit()
    db.refresh(saved)
    return saved, True


def update_saved_search(
    db: Session,
    user: User,
    saved_search_id,
    *,
    name: str | None = None,
    alerts_enabled: bool | None = None,
) -> SavedSearch:
    saved = _owned_saved_search(db, user, saved_search_id)
    if name is not None:
        saved.name = name.strip()[:80] or None
    if alerts_enabled is not None and alerts_enabled != saved.alerts_enabled:
        saved.alerts_enabled = alerts_enabled
        if alerts_enabled:
            # Turning alerts back on must not announce everything listed while they were off.
            saved.last_checked_at = utcnow()
    db.commit()
    db.refresh(saved)
    return saved


def delete_saved_search(db: Session, user: User, saved_search_id) -> None:
    saved = _owned_saved_search(db, user, saved_search_id)
    db.delete(saved)
    db.commit()


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def new_product_matches(db: Session, saved: SavedSearch, since: datetime, limit: int = 20) -> list[Product]:
    from app.services.search_suggest_service import _product_text_match

    filters = saved.filters or {}
    statement = select(Product).where(customer_visible_product_filters(), Product.created_at > since)
    if saved.query:
        statement = statement.where(_product_text_match(saved.query))
    if category := filters.get("category"):
        statement = statement.where(
            Product.category_slugs.any(category) | (func.lower(Product.category) == category.lower())
        )
    if subcategory := filters.get("subcategory"):
        statement = statement.where(
            Product.subcategory_slugs.any(subcategory) | (func.lower(Product.subcategory) == subcategory.lower())
        )
    if store := filters.get("store"):
        statement = statement.where(
            Product.store_id.in_(select(Store.id).where((Store.id == store) | (Store.slug == store)))
        )
    if (low := _float(filters.get("min_price"))) is not None:
        statement = statement.where(Product.price >= low)
    if (high := _float(filters.get("max_price"))) is not None:
        statement = statement.where(Product.price <= high)
    return list(db.scalars(statement.order_by(Product.created_at.desc()).limit(limit)))


def new_service_matches(db: Session, saved: SavedSearch, since: datetime, limit: int = 20) -> list[Service]:
    from app.controllers.service_controller import _filtered_services_stmt

    filters = saved.filters or {}
    statement = _filtered_services_stmt(
        query=saved.query or None,
        category_id=filters.get("category_id"),
        store_id=None,
        city=filters.get("city"),
        min_price=_float(filters.get("min_price")),
        max_price=_float(filters.get("max_price")),
        min_rating=_float(filters.get("min_rating")),
        location_mode=None,
        booking_type=None,
    ).where(Service.created_at > since)
    return list(db.scalars(statement.order_by(Service.created_at.desc()).limit(limit)))


def describe_saved_search(saved: SavedSearch) -> str:
    if saved.name:
        return saved.name
    if saved.query:
        return f"“{saved.query}”"
    return "your saved search"


def process_saved_search_alerts(db: Session, *, now: datetime | None = None) -> int:
    """Send the daily "new results" notices that are due. Returns how many.

    A search is due when alerts are on and it has not been announced in the
    last day. Due searches with nothing new move their boundary forward so the
    next run does not re-scan the same window; searches skipped for the
    per-shopper cap keep their boundary, so nothing is lost, only delayed.
    """
    now = now or utcnow()
    due_before = now - SAVED_SEARCH_INTERVAL
    rows = db.execute(
        select(SavedSearch, User)
        .join(User, User.id == SavedSearch.user_id)
        .where(
            SavedSearch.alerts_enabled.is_(True),
            (SavedSearch.last_notified_at.is_(None)) | (SavedSearch.last_notified_at <= due_before),
        )
        .order_by(SavedSearch.last_checked_at)
        .limit(SAVED_SEARCH_BATCH)
    ).all()

    sent_today: dict = {}
    sent = 0
    for saved, user in rows:
        since = saved.last_checked_at
        if saved.scope == "services":
            matches = new_service_matches(db, saved, since)
            titles = [s.title for s in matches]
        else:
            matches = new_product_matches(db, saved, since)
            titles = [p.title for p in matches]

        if not matches:
            saved.last_checked_at = now
            continue

        if user.id not in sent_today:
            sent_today[user.id] = _sent_today(db, user.id, SAVED_SEARCH_KIND, now)
        if sent_today[user.id] >= SAVED_SEARCH_NOTICES_PER_USER_PER_DAY:
            continue

        count = len(matches)
        noun = "result" if count == 1 else "results"
        more = "" if count <= 2 else f" and {count - 2} more"
        shown = ", ".join(titles[:2])
        count_text = f"{count}+" if count >= 20 else str(count)
        _notify(
            db,
            user,
            kind=SAVED_SEARCH_KIND,
            title=f"New {noun} for {describe_saved_search(saved)}"[:160],
            body=f"{count_text} new {noun}: {shown}{more}.",
            icon="search-outline",
            route_type="saved_search",
            route_target_id=str(saved.id),
        )
        saved.last_checked_at = now
        saved.last_notified_at = now
        sent_today[user.id] += 1
        sent += 1
    db.flush()
    return sent


def run_saved_search_alerts() -> str:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        sent = process_saved_search_alerts(db)
        db.commit()
        return f"saved search alerts sent: {sent}"
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_shopper_alerts() -> None:
    """Both jobs, for the one scheduler entry. Isolated: one failing must not
    stop the other."""
    for job in (run_price_alerts, run_saved_search_alerts):
        try:
            job()
        except Exception:  # noqa: BLE001
            logger.exception("Shopper alerts job %s failed", job.__name__)
