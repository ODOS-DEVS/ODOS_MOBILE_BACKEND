from datetime import UTC, datetime, timedelta
from typing import TypedDict

from fastapi import HTTPException, status
from sqlalchemy import Select, false, func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    Category,
    FlashSaleEvent,
    FlashSaleEventProduct,
    FlashSaleReminder,
    Market,
    Order,
    OrderItem,
    Product,
    PromoBanner,
    Store,
    User,
)
from app.schemas.catalog import FlashSaleEventRead, ProductRead
from app.services.delivery_service import get_delivery_config
from app.services.discovery_rotation_service import (
    rotate_for_discovery,
    rotation_bucket,
    rotation_seed,
)
from app.services.distance_pricing import distance_terms
from app.services.finance_math import round_money
from app.services.inventory_service import (
    PLATFORM_STORE_SLUG,
    customer_visible_product_filters,
)
from app.services.order_state_service import EARNED_REVENUE
from app.services.package_pricing_service import annotate_store_delivery
from app.services.pricing_service import (
    get_campaign_price_map,
    get_flash_sale_context_map,
    resolve_effective_product_price,
)

#: How far back sales count towards what is popular.
POPULAR_WINDOW = timedelta(days=90)


class FlashProductContext(TypedDict):
    ends_at: datetime
    slug: str
    title: str


def _normalize_filter_value(value: str) -> str:
    cleaned = "".join(character if character.isalnum() else "-" for character in value.lower().strip())
    return "-".join(segment for segment in cleaned.split("-") if segment)


def _normalized_column_value(column):
    return func.btrim(
        func.regexp_replace(func.lower(func.coalesce(column, "")), r"[^a-z0-9]+", "-", "g"),
        "-",
    )


def _find_category_for_filter(db: Session, category: str) -> Category | None:
    cleaned = category.strip()
    if not cleaned:
        return None

    normalized = _normalize_filter_value(cleaned)
    slug_candidates = {cleaned, normalized}

    for slug in slug_candidates:
        if not slug:
            continue
        match = db.scalar(
            select(Category).where(
                Category.slug == slug,
                Category.is_active.is_(True),
            )
        )
        if match:
            return match

    for entry in list_catalog_categories(db):
        if entry.slug in slug_candidates:
            return entry
        if _normalize_filter_value(entry.slug) in slug_candidates:
            return entry
        if _normalize_filter_value(entry.title) == normalized:
            return entry
        if entry.title.strip().lower() == cleaned.lower():
            return entry

    return None


def _category_slug_variants(category: str, category_row: Category | None) -> list[str]:
    variants: set[str] = set()
    cleaned = category.strip()
    normalized = _normalize_filter_value(cleaned)

    if cleaned:
        variants.add(cleaned)
    if normalized:
        variants.add(normalized)

    if category_row:
        variants.add(category_row.slug)
        variants.add(_normalize_filter_value(category_row.slug))
        variants.add(_normalize_filter_value(category_row.title))

    return [value for value in variants if value]


def _build_category_match_filters(db: Session, category: str) -> list:
    """Match a product on its own category: the slugs it carries, its label, or its audience.

    Everything here reads a column on the **product**. The store it belongs to is deliberately
    not consulted.

    It used to be. A store declares who it serves through `audience_slugs`, and that was OR-ed
    into this filter, so every product in a store that had ticked "men" answered a `gents`
    query. One beauty shop serving all three audiences put 58 skincare products into Gents,
    against 19 that were actually men's — a shopper tapping Gents mostly got women's skincare.

    `audience` is the parameter for "who is this store for" and still searches store tags. A
    category is a statement about the product.
    """
    category_row = _find_category_for_filter(db, category)
    slug_variants = _category_slug_variants(category, category_row)
    filters = []

    if slug_variants:
        filters.append(Product.category_slugs.overlap(slug_variants))
        for slug in slug_variants:
            filters.append(Product.category_slugs.contains([slug]))
            # The product's own audience, not its store's: a product filed as menswear
            # belongs in Gents even if its category_slugs were never filled in.
            filters.append(Product.audience_slug == slug)

    if category_row:
        title_normalized = _normalize_filter_value(category_row.title)
        filters.append(func.lower(Product.category) == category_row.title.strip().lower())
        filters.append(_normalized_column_value(Product.category) == title_normalized)
        filters.append(Product.category_slugs.contains([category_row.slug]))

    normalized = _normalize_filter_value(category)
    if normalized:
        filters.append(_normalized_column_value(Product.category) == normalized)

    return filters


def list_catalog_categories(db: Session) -> list[Category]:
    return list(
        db.scalars(
            select(Category)
            .where(Category.is_active.is_(True))
            .order_by(Category.sort_order.asc(), Category.title.asc())
        ).all()
    )


def list_catalog_products(
    db: Session,
    *,
    audience: str | None = None,
    section: str | None = None,
    placement: str | None = None,
    flash_event: str | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    store_id: str | None = None,
    max_age_days: int | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> list[Product]:
    from app.services.inventory_service import customer_visible_product_filters

    statement: Select[tuple[Product]] = select(Product).where(
        customer_visible_product_filters(),
    )

    if audience:
        normalized_audience = _normalize_filter_value(audience)
        category_row = db.scalar(
            select(Category).where(
                Category.slug == normalized_audience,
                Category.is_active.is_(True),
            )
        )

        audience_filters = [
            Product.audience_slug == audience,
            Product.category_slugs.contains([normalized_audience]),
            _normalized_column_value(Product.category) == normalized_audience,
        ]

        if category_row:
            audience_filters.append(
                _normalized_column_value(Product.category)
                == _normalize_filter_value(category_row.title)
            )
            audience_filters.append(Product.category_slugs.contains([category_row.slug]))

        statement = statement.outerjoin(Store, Product.store_id == Store.id)
        audience_filters.append(Store.audience_slugs.contains([audience]))
        statement = statement.where(or_(*audience_filters))

    if section:
        statement = statement.where(Product.section == section)

    if flash_event:
        # Naming a sale is enough. This used to count only beside a placement, so
        # a link to one sale opened the whole catalogue.
        event_product_ids = _get_flash_event_product_ids(db, flash_event)
        statement = statement.where(
            Product.id.in_(event_product_ids) if event_product_ids else false()
        )
    elif placement:
        if placement == "flash-sale":
            live_product_ids = _get_live_flash_event_product_ids(db)
            if live_product_ids:
                statement = statement.where(Product.id.in_(live_product_ids))
            else:
                statement = statement.where(
                    (Product.section == placement)
                    | (Product.section == "flash_sales")
                    | Product.placement_tags.contains([placement])
                )
        else:
            tagged = (Product.section == placement) | Product.placement_tags.contains([placement])
            if placement == "popular":
                # What ODOS picked by hand comes first, then what people really buy.
                sold = (
                    select(OrderItem.product_id, func.sum(OrderItem.quantity).label("units"))
                    .join(Order, OrderItem.order_id == Order.id)
                    .where(*EARNED_REVENUE, Order.paid_at >= datetime.now(UTC) - POPULAR_WINDOW)
                    .group_by(OrderItem.product_id)
                    .subquery()
                )
                tagged = func.coalesce(tagged, false())
                statement = (
                    statement.outerjoin(sold, sold.c.product_id == Product.id)
                    .where(tagged | sold.c.units.is_not(None))
                    .order_by(tagged.desc(), func.coalesce(sold.c.units, 0).desc())
                )
            else:
                statement = statement.where(tagged)

    if category:
        category_filters = _build_category_match_filters(db, category)
        statement = statement.where(or_(*category_filters)) if category_filters else statement.where(false())

    if subcategory:
        normalized_subcategory = _normalize_filter_value(subcategory)
        cleaned_subcategory = subcategory.strip()
        subcategory_filters = [
            Product.subcategory_slugs.contains([normalized_subcategory]),
            _normalized_column_value(Product.subcategory) == normalized_subcategory,
        ]
        if cleaned_subcategory:
            subcategory_filters.append(
                func.lower(Product.subcategory) == cleaned_subcategory.lower()
            )
        statement = statement.where(or_(*subcategory_filters))

    if store_id:
        statement = statement.where(Product.store_id == store_id)

    if max_age_days is not None:
        cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
        statement = statement.where(Product.created_at >= cutoff)

    if placement == "flash-sale":
        statement = statement.order_by(Product.sort_order.asc(), Product.updated_at.desc())
    elif max_age_days is not None:
        statement = statement.order_by(Product.created_at.desc())
    else:
        statement = statement.order_by(Product.sort_order.asc(), Product.title.asc())

    if offset is not None:
        statement = statement.offset(max(offset, 0))

    if limit is not None:
        statement = statement.limit(limit)

    return list(db.scalars(statement).all())


def get_catalog_product(db: Session, product_id: str) -> Product | None:
    from app.services.inventory_service import customer_visible_product_filters

    return db.scalar(
        select(Product).where(
            Product.id == product_id,
            customer_visible_product_filters(),
        )
    )


def list_markets(db: Session) -> list[Market]:
    return list(
        db.scalars(
            select(Market)
            .where(Market.is_active.is_(True))
            .order_by(Market.sort_order.asc(), Market.title.asc())
        ).all()
    )


def annotate_store_verification(db: Session, stores: list[Store] | Store | None) -> None:
    """Attach `is_verified` to store rows for serialization.

    Mirrors `annotate_store_delivery`: computed at read time rather than stored,
    because the answer lives on the vendor's own approval status and a copy on
    the store row would go stale the moment a vendor was suspended.

    Resolved in one query for the whole list — doing it per store would put a
    round trip behind every card on the stores page.
    """
    from app.controllers.saved_store_controller import verified_store_ids

    rows = [stores] if isinstance(stores, Store) else [s for s in (stores or []) if s]
    if not rows:
        return
    verified = verified_store_ids(db, [store.id for store in rows])
    for store in rows:
        store.is_verified = store.id in verified


def list_stores(
    db: Session,
    *,
    market_slug: str | None = None,
    category: str | None = None,
    audience: str | None = None,
    rotate: bool = False,
    bucket: int | None = None,
) -> list[Store]:
    statement: Select[tuple[Store]] = select(Store).where(
        Store.is_active.is_(True),
        Store.status == "active",
        Store.is_on_vacation.is_(False),
        # Filtered here rather than relied on being empty. The rotation drops
        # stores with nothing to sell, which hid this by accident -- but
        # `list_stores` is the shopper's definition of "shops on ODOS", and the
        # support shop is not one of them whatever else changes.
        Store.slug != PLATFORM_STORE_SLUG,
    )

    if market_slug:
        statement = statement.where(Store.market_slug == market_slug)

    if category:
        statement = statement.where(Store.category == category)

    if audience:
        statement = statement.where(Store.audience_slugs.contains([audience]))

    statement = statement.order_by(Store.sort_order.asc(), Store.title.asc())

    stores = list(db.scalars(statement).all())
    # "Free delivery" is the strongest badge a shop can wear on a card, so it
    # has to reach the browse list, not only the store page.
    annotate_store_delivery(stores, get_delivery_config(db), distance_terms(db))
    annotate_store_verification(db, stores)

    if rotate:
        stores = rotate_stores_for_discovery(db, stores, bucket=bucket)
    return stores


#: Shops with nothing to sell are held out of a rotated list rather than
#: down-ranked. A guaranteed slot would otherwise eventually hand the front page
#: to an empty shelf, and a shopper who taps through to nothing does not conclude
#: the shop is new -- they conclude ODOS is.
def _sellable_product_counts(db: Session, store_ids: list[str]) -> dict[str, int]:
    """Things a shopper can buy *or book* from each store.

    Counted products only, so a services-only provider had "nothing to sell"
    and was dropped from /catalog/stores -- the storefront a service listing
    links to never appeared in discovery (INT-002). Live service listings, by
    the same rule the public services catalogue uses, count too.
    """
    if not store_ids:
        return {}
    from app.models.service import Service

    counts: dict[str, int] = {}
    rows = db.execute(
        select(Product.store_id, func.count(Product.id))
        .where(Product.store_id.in_(store_ids), customer_visible_product_filters())
        .group_by(Product.store_id)
    ).all()
    for store_id, count in rows:
        counts[store_id] = counts.get(store_id, 0) + int(count)
    service_rows = db.execute(
        select(Service.store_id, func.count(Service.id))
        .join(Store, Store.id == Service.store_id)
        .where(
            Service.store_id.in_(store_ids),
            Service.status == "active",
            Store.is_active.is_(True),
            Store.offerings.any("services"),
        )
        .group_by(Service.store_id)
    ).all()
    for store_id, count in service_rows:
        counts[store_id] = counts.get(store_id, 0) + int(count)
    return counts


def _store_discovery_score(store: Store, product_count: int) -> float:
    """How strongly a shop deserves the front page, from what we can measure.

    Deliberately shallow: every term reads off the row or off one grouped count,
    because this runs on a cached list request and a per-store query here would
    be a round trip per card.

    Order volume would be the better signal and is not on the store row. When it
    is, it belongs here -- rating is what a handful of customers said, which is
    noisier than what everybody did.
    """
    score = 1.0

    # Ratings start at 0 for a shop nobody has reviewed, which is not the same
    # as a bad shop. An unrated shop sits at the midpoint rather than the floor,
    # so it is not buried before it has had the chance to earn anything.
    score += (float(store.rating) if store.rating else 2.5) / 2.0

    # ODOS has read this business's certificate. That is the strongest thing we
    # can say about a shop to a stranger.
    if (store.verification_status or "unverified") == "verified":
        score += 1.5

    # A shop with one item is a thinner visit than one with forty, and the curve
    # flattens because the difference between 40 and 400 does not matter here.
    score += min(product_count, 20) / 20.0

    # The admin's own hand-ranking, kept as a gentle nudge rather than the
    # ordering it used to be on its own.
    score += max(0.0, (50 - min(store.sort_order or 0, 50)) / 50.0) * 0.5

    return score


def rotate_stores_for_discovery(
    db: Session, stores: list[Store], *, bucket: int | None = None
) -> list[Store]:
    """Reorder a shop list so a later visit does not look like the last one.

    The old order was `sort_order, title` -- fixed forever, which meant a shop
    far enough down it never reached the front page at all, however good it was.
    """
    counts = _sellable_product_counts(db, [store.id for store in stores])
    stocked = [store for store in stores if counts.get(store.id, 0) > 0]
    if not stocked:
        # Nothing has stock. Returning the original order is more honest than
        # rotating an empty shelf into a different empty shelf.
        return stores

    period = rotation_bucket() if bucket is None else bucket
    return rotate_for_discovery(
        stocked,
        limit=len(stocked),
        bucket=period,
        seed=rotation_seed(period),
        identity=lambda store: store.id,
        score=lambda store: _store_discovery_score(store, counts.get(store.id, 0)),
    )


def get_store(db: Session, store_id: str) -> Store | None:
    """One shop or provider, by id or by slug.

    Slug as well as id, matching `get_public_service`. The website resolves a
    storefront URL by fetching the whole store list and finding the slug in
    it -- a list that drops stores with nothing to sell, so a services-only
    provider was not in it and their profile page had nothing to render. The
    page a service listing links to is exactly the page that was missing.

    A shop on vacation still opens, with its message: its products stay listed,
    and saved links and past orders lead here. Orders are refused at checkout.
    """
    store = db.scalar(
        select(Store).where(
            or_(Store.id == store_id, Store.slug == store_id),
            Store.is_active.is_(True),
            Store.status == "active",
        )
    )
    annotate_store_delivery(store, get_delivery_config(db), distance_terms(db))
    annotate_store_verification(db, store)
    return store


def list_promo_banners(db: Session, *, placement: str | None = None) -> list[PromoBanner]:
    now = datetime.now(UTC)
    statement = (
        select(PromoBanner)
        .where(PromoBanner.is_active.is_(True))
        .order_by(PromoBanner.sort_order.asc(), PromoBanner.created_at.desc())
    )
    if placement:
        normalized_placement = placement.strip().lower()
        statement = statement.where(PromoBanner.placement == normalized_placement)

    banners = list(db.scalars(statement).all())

    active_banners: list[PromoBanner] = []
    for banner in banners:
        if banner.starts_at and banner.starts_at > now:
            continue
        if banner.ends_at and banner.ends_at < now:
            continue
        active_banners.append(banner)

    return active_banners


def _flash_event_is_live(event: FlashSaleEvent, now: datetime) -> bool:
    if not event.is_active:
        return False
    if event.starts_at and event.starts_at > now:
        return False
    return not event.ends_at <= now


def _normalize_event_slug(value: str) -> str:
    cleaned = "".join(character if character.isalnum() else "-" for character in value.lower().strip())
    return "-".join(segment for segment in cleaned.split("-") if segment)


def _get_live_flash_events(db: Session, *, slug: str | None = None) -> list[FlashSaleEvent]:
    now = datetime.now(UTC)
    statement = select(FlashSaleEvent).order_by(
        FlashSaleEvent.sort_order.asc(),
        FlashSaleEvent.ends_at.asc(),
    )
    if slug:
        statement = statement.where(FlashSaleEvent.slug == _normalize_event_slug(slug))

    events = list(db.scalars(statement).all())
    return [event for event in events if _flash_event_is_live(event, now)]


def _get_flash_event_product_ids(db: Session, slug: str) -> list[str]:
    events = _get_live_flash_events(db, slug=slug)
    if not events:
        return []

    event = events[0]
    return list(
        db.scalars(
            select(FlashSaleEventProduct.product_id)
            .where(FlashSaleEventProduct.event_id == event.id)
            .order_by(FlashSaleEventProduct.sort_order.asc(), FlashSaleEventProduct.product_id.asc())
        ).all()
    )


def _get_live_flash_event_product_ids(db: Session) -> list[str]:
    events = _get_live_flash_events(db)
    if not events:
        return []

    event_ids = [event.id for event in events]
    rows = list(
        db.scalars(
            select(FlashSaleEventProduct.product_id)
            .where(FlashSaleEventProduct.event_id.in_(event_ids))
            .order_by(FlashSaleEventProduct.sort_order.asc(), FlashSaleEventProduct.product_id.asc())
        ).all()
    )

    seen: set[str] = set()
    ordered: list[str] = []
    for product_id in rows:
        if product_id in seen:
            continue
        seen.add(product_id)
        ordered.append(product_id)
    return ordered


def build_flash_product_context_map(
    db: Session,
    product_ids: list[str],
) -> dict[str, FlashProductContext]:
    if not product_ids:
        return {}

    now = datetime.now(UTC)
    rows = db.execute(
        select(
            FlashSaleEventProduct.product_id,
            FlashSaleEvent.ends_at,
            FlashSaleEvent.slug,
            FlashSaleEvent.title,
        )
        .join(FlashSaleEvent, FlashSaleEvent.id == FlashSaleEventProduct.event_id)
        .where(
            FlashSaleEventProduct.product_id.in_(product_ids),
            FlashSaleEvent.is_active.is_(True),
            FlashSaleEvent.ends_at > now,
            or_(FlashSaleEvent.starts_at.is_(None), FlashSaleEvent.starts_at <= now),
        )
        .order_by(FlashSaleEvent.ends_at.asc())
    ).all()

    context_map: dict[str, FlashProductContext] = {}
    for product_id, ends_at, slug, title in rows:
        if product_id in context_map:
            continue
        context_map[product_id] = {
            "ends_at": ends_at,
            "slug": slug,
            "title": title,
        }
    return context_map


def serialize_catalog_products(db: Session, products: list[Product]) -> list[ProductRead]:
    if not products:
        return []

    product_ids = [product.id for product in products]
    flash_map = get_flash_sale_context_map(db, product_ids)
    # Campaign prices are resolved here too, so a product in a live campaign shows the same
    # price in a grid, on its own page and in the cart. Painting it on in the campaign
    # response alone is what let a shopper be shown 350 and charged 450.
    campaign_map = get_campaign_price_map(db, product_ids)
    now = datetime.now(UTC)
    serialized: list[ProductRead] = []
    for product in products:
        pricing = resolve_effective_product_price(
            product,
            flash_context=flash_map.get(product.id),
            campaign_context=campaign_map.get(product.id),
            now=now,
        )
        payload = ProductRead.model_validate(product).model_dump()
        # Exactly as stored, to the pesewa (D20). Rounding to whole cedis
        # listed a 150.50 product at 150, and checkout, which prices from the
        # database, then refused it as "price changed": a pesewa product
        # could never be bought (UX-027). PriceOut still serialises whole
        # amounts as integers.
        payload["price"] = round_money(pricing.sale_price)
        payload["old_price"] = (
            round_money(pricing.compare_at_price)
            if pricing.compare_at_price is not None
            else None
        )
        payload["discount"] = pricing.discount_label
        if pricing.flash_sale_ends_at:
            payload["flash_sale_ends_at"] = pricing.flash_sale_ends_at
            payload["flash_sale_event_slug"] = pricing.flash_event_slug
            payload["flash_sale_event_title"] = pricing.flash_event_title
            payload["flash_sale_stock_limit"] = pricing.flash_stock_limit
            payload["flash_sale_units_remaining"] = pricing.flash_units_remaining
            payload["flash_sale_max_per_user"] = pricing.flash_max_per_user
        serialized.append(ProductRead.model_validate(payload))
    return serialized


def serialize_catalog_product(db: Session, product: Product | None) -> ProductRead | None:
    if product is None:
        return None
    return serialize_catalog_products(db, [product])[0]


def list_active_flash_sale_events(db: Session) -> list[FlashSaleEventRead]:
    now = datetime.now(UTC)
    events = _get_live_flash_events(db)
    if not events:
        return []

    counts = dict(
        db.execute(
            select(FlashSaleEventProduct.event_id, func.count())
            .where(FlashSaleEventProduct.event_id.in_([event.id for event in events]))
            .group_by(FlashSaleEventProduct.event_id)
        ).all()
    )

    payload: list[FlashSaleEventRead] = []
    for event in events:
        seconds_remaining = max(int((event.ends_at - now).total_seconds()), 0)
        payload.append(
            FlashSaleEventRead(
                id=event.id,
                slug=event.slug,
                title=event.title,
                subtitle=event.subtitle,
                image_url=event.image_url,
                starts_at=event.starts_at,
                ends_at=event.ends_at,
                sort_order=event.sort_order,
                product_count=int(counts.get(event.id, 0)),
                seconds_remaining=seconds_remaining,
            )
        )
    return payload


def list_upcoming_flash_sale_events(db: Session) -> list[FlashSaleEventRead]:
    """Scheduled-but-not-started events, soonest first.

    This is what "notify me" hangs off: an event with no future start
    (starts_at null means live-on-activation) never appears here.
    """
    now = datetime.now(UTC)
    events = [
        event
        for event in db.scalars(
            select(FlashSaleEvent)
            .where(FlashSaleEvent.is_active.is_(True), FlashSaleEvent.starts_at.is_not(None))
            .order_by(FlashSaleEvent.starts_at.asc())
        ).all()
        if event.starts_at and event.starts_at > now and event.ends_at > now
    ]
    if not events:
        return []
    counts = dict(
        db.execute(
            select(FlashSaleEventProduct.event_id, func.count())
            .where(FlashSaleEventProduct.event_id.in_([event.id for event in events]))
            .group_by(FlashSaleEventProduct.event_id)
        ).all()
    )
    return [
        FlashSaleEventRead(
            id=event.id,
            slug=event.slug,
            title=event.title,
            subtitle=event.subtitle,
            image_url=event.image_url,
            starts_at=event.starts_at,
            ends_at=event.ends_at,
            sort_order=event.sort_order,
            product_count=int(counts.get(event.id, 0)),
            seconds_remaining=max(int((event.ends_at - datetime.now(UTC)).total_seconds()), 0),
        )
        for event in events
    ]


def set_flash_sale_reminder(db: Session, user: User, event_id: str) -> dict[str, bool]:
    """Idempotent: asking twice is one reminder."""
    event = db.get(FlashSaleEvent, event_id)
    now = datetime.now(UTC)
    if not event or not event.is_active or event.ends_at <= now:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That flash sale isn't available.",
        )
    if not event.starts_at or event.starts_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This flash sale has already started.",
        )
    existing = db.scalar(
        select(FlashSaleReminder).where(
            FlashSaleReminder.event_id == event.id,
            FlashSaleReminder.user_id == user.id,
        )
    )
    if not existing:
        db.add(FlashSaleReminder(event_id=event.id, user_id=user.id))
        db.commit()
    return {"reminder_set": True}


def unset_flash_sale_reminder(db: Session, user: User, event_id: str) -> dict[str, bool]:
    existing = db.scalar(
        select(FlashSaleReminder).where(
            FlashSaleReminder.event_id == event_id,
            FlashSaleReminder.user_id == user.id,
        )
    )
    if existing:
        db.delete(existing)
        db.commit()
    return {"reminder_set": False}


def list_my_flash_sale_reminders(db: Session, user: User) -> list[str]:
    """Event ids the user has reminders on — enough for a client to light buttons up."""
    rows = db.scalars(
        select(FlashSaleReminder.event_id).where(FlashSaleReminder.user_id == user.id)
    ).all()
    return [str(event_id) for event_id in rows]


def list_flash_sale_event_products(db: Session, slug: str) -> list[ProductRead]:
    product_ids = _get_flash_event_product_ids(db, slug)
    if not product_ids:
        return []

    from app.services.inventory_service import customer_visible_product_filters

    products = list(
        db.scalars(
            select(Product).where(
                Product.id.in_(product_ids),
                customer_visible_product_filters(),
            )
        ).all()
    )
    product_map = {product.id: product for product in products}
    ordered = [product_map[product_id] for product_id in product_ids if product_id in product_map]
    return serialize_catalog_products(db, ordered)


def search_products(
    db: Session,
    query: str,
    user_id: str | None = None,
    limit: int = 30,
) -> dict:
    """Search products using enhanced search with multiple ranking signals."""
    from app.services.enhanced_search_service import search_products as search_enhanced

    if not query or not query.strip():
        return {
            "query": query,
            "results": [],
            "total_count": 0,
            "has_more": False,
        }

    # Use enhanced search service
    search_results = search_enhanced(db, query, limit=limit, user_id=user_id)

    # One load and one serialisation pass for the whole page of results
    # (INT-009): this used to re-read and serialise each product on its own.
    products = {
        product.id: product
        for product in db.scalars(
            select(Product).where(
                Product.id.in_([r.product_id for r in search_results]),
                Product.status == "active",
                Product.stock > 0,
            )
        )
    } if search_results else {}
    kept = [r for r in search_results if r.product_id in products]
    serialized = serialize_catalog_products(db, [products[r.product_id] for r in kept])
    result_list = [
        {
            "product": product,
            "relevance_score": search_result.relevance_score,
            "reason": search_result.reason,
        }
        for search_result, product in zip(kept, serialized, strict=True)
    ]

    return {
        "query": query,
        "results": result_list,
        "total_count": len(result_list),
        "has_more": False,
    }
