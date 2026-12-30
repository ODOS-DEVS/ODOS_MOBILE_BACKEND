from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.controllers.campaign_controller import (
    get_public_campaign_detail,
    list_public_campaigns,
)
from app.controllers.catalog_controller import (
    get_catalog_product,
    get_store,
    list_active_flash_sale_events,
    list_catalog_categories,
    list_catalog_products,
    list_flash_sale_event_products,
    list_markets,
    list_my_flash_sale_reminders,
    list_promo_banners,
    list_stores,
    list_upcoming_flash_sale_events,
    search_products,
    serialize_catalog_product,
    serialize_catalog_products,
    set_flash_sale_reminder,
    unset_flash_sale_reminder,
)
from app.controllers.deals_controller import get_deals_hub
from app.core.auth import get_current_user, get_optional_current_user
from app.core.cache import (
    TTL_CATEGORIES,
    TTL_FLASH_SALE_EVENTS,
    TTL_HOMEPAGE_LAYOUT,
    TTL_MARKETS,
    TTL_PRODUCT_DETAIL,
    TTL_PROMO_BANNERS,
    TTL_STORE_DETAIL,
    TTL_STORES_LIST,
    build_products_cache_key,
    build_stores_cache_key,
    cache_get_json,
    cache_seconds_left,
    cache_set_json,
    cached_item,
    cached_list,
    products_list_ttl,
    set_cache_control,
)
from app.core.database import get_db
from app.core.promo_banner_config import PROMO_CAMPAIGN_TAGS
from app.models import User
from app.schemas.catalog import (
    CategoryRead,
    DealsHubRead,
    FlashSaleEventRead,
    MarketRead,
    MerchandisingCampaignDetailRead,
    MerchandisingCampaignRead,
    ProductRead,
    PromoBannerRead,
    StoreRead,
    StoreSectionDetailRead,
    StoreSectionRead,
)
from app.schemas.homepage import HomepageLayoutRead
from app.services.deal_catalog_service import list_deal_products
from app.services.discovery_rotation_service import rotation_bucket
from app.services.homepage_layout_service import (
    CACHE_KEY as HOMEPAGE_LAYOUT_CACHE_KEY,
)
from app.services.homepage_layout_service import (
    default_sections,
    resolve_effective_layout,
)
from app.services.pricing_service import seconds_until_prices_change
from app.services.store_section_service import list_sections, products_in_section

router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.get("/categories", response_model=list[CategoryRead])
def get_categories(response: Response, db: Session = Depends(get_db)):
    return cached_list(
        key="catalog:categories",
        ttl_seconds=TTL_CATEGORIES,
        schema=CategoryRead,
        loader=lambda: list_catalog_categories(db),
        response=response,
    )


@router.get("/homepage-layout", response_model=HomepageLayoutRead)
def get_homepage_layout(response: Response, db: Session = Depends(get_db)):
    """How the storefront should arrange its home page.

    Public, and deliberately forgiving: `is_default` true with the built-in
    order means nothing has been published yet, which is the normal state
    until an administrator arranges the page for the first time. A client that
    cannot reach this, or reads something it does not understand, is expected
    to render its own order rather than nothing.
    """
    # Cached like the rest of the catalogue, and dropped the moment an
    # administrator publishes -- see `invalidate_homepage_layout`. Without the
    # cache that invalidation would be a call that cleared nothing, and with
    # it but no invalidation a publish would take a TTL to appear and get
    # published twice.
    return cached_item(
        key=HOMEPAGE_LAYOUT_CACHE_KEY,
        ttl_seconds=TTL_HOMEPAGE_LAYOUT,
        schema=HomepageLayoutRead,
        loader=lambda: _effective_layout(db),
        response=response,
    )


def _effective_layout(db: Session) -> HomepageLayoutRead:
    layout = resolve_effective_layout(db)
    if layout is None:
        return HomepageLayoutRead(sections=default_sections(), is_default=True)
    return HomepageLayoutRead(
        sections=layout.sections or [],
        is_default=False,
        updated_at=layout.published_at or layout.updated_at,
    )


@router.get("/products", response_model=list[ProductRead])
def get_products(
    response: Response,
    audience: str | None = Query(default=None, max_length=50),
    section: str | None = Query(default=None, max_length=50),
    placement: str | None = Query(default=None, max_length=50),
    flash_event: str | None = Query(default=None, max_length=80),
    category: str | None = Query(default=None, max_length=120),
    subcategory: str | None = Query(default=None, max_length=120),
    store_id: str | None = Query(default=None, max_length=100),
    max_age_days: int | None = Query(default=None, ge=1, le=90),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
    db: Session = Depends(get_db),
):
    cache_key = build_products_cache_key(
        audience=audience,
        section=section,
        placement=placement,
        flash_event=flash_event,
        category=category,
        subcategory=subcategory,
        store_id=store_id,
        max_age_days=max_age_days,
        limit=limit,
        offset=offset,
    )
    ttl = products_list_ttl(section=section, placement=placement)

    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, ttl), hit=True)
        return [ProductRead.model_validate(item) for item in cached]

    products = list_catalog_products(
        db,
        audience=audience,
        section=section,
        placement=placement,
        flash_event=flash_event,
        category=category,
        subcategory=subcategory,
        store_id=store_id,
        max_age_days=max_age_days,
        limit=limit,
        offset=offset,
    )
    serialized = serialize_catalog_products(db, products)
    payload = [item.model_dump(mode="json") for item in serialized]
    ttl = seconds_until_prices_change(db, ttl)
    cache_set_json(cache_key, payload, ttl)
    set_cache_control(response, ttl, hit=False)
    return serialized


@router.get("/products/{product_id}", response_model=ProductRead)
def get_product(product_id: str, response: Response, db: Session = Depends(get_db)):
    cache_key = f"catalog:product:{product_id}"
    ttl = TTL_PRODUCT_DETAIL

    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, ttl), hit=True)
        return ProductRead.model_validate(cached)

    product = get_catalog_product(db, product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That product was not found.",
        )

    serialized = serialize_catalog_product(db, product)
    if serialized is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That product was not found.",
        )

    ttl = seconds_until_prices_change(db, ttl)
    cache_set_json(cache_key, serialized.model_dump(mode="json"), ttl)
    set_cache_control(response, ttl, hit=False)
    return serialized


@router.get("/search")
def search_endpoint(
    q: str = Query(..., min_length=1, max_length=120, description="Search query"),
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_current_user),
):
    """Search products with enhanced ranking and click learning."""
    user_id = current_user.id if current_user else None
    return search_products(db, q, user_id=user_id, limit=limit)


@router.get("/markets", response_model=list[MarketRead])
def get_markets(response: Response, db: Session = Depends(get_db)):
    return cached_list(
        key="catalog:markets",
        ttl_seconds=TTL_MARKETS,
        schema=MarketRead,
        loader=lambda: list_markets(db),
        response=response,
    )


@router.get("/stores", response_model=list[StoreRead])
def get_stores(
    response: Response,
    market_slug: str | None = Query(default=None, max_length=50),
    category: str | None = Query(default=None, max_length=120),
    audience: str | None = Query(default=None, max_length=50),
    db: Session = Depends(get_db),
):
    # The arrangement changes with the rotation bucket, so the bucket is part of
    # the key. Without it the cache would pin one arrangement for its whole TTL
    # past the point the bucket had moved on, and a visitor would be served the
    # previous rotation for up to two minutes after it expired.
    bucket = rotation_bucket()
    cache_key = build_stores_cache_key(
        market_slug=market_slug,
        category=category,
        audience=audience,
        rotation_bucket=bucket,
    )

    return cached_list(
        key=cache_key,
        ttl_seconds=TTL_STORES_LIST,
        schema=StoreRead,
        loader=lambda: list_stores(
            db,
            market_slug=market_slug,
            category=category,
            audience=audience,
            # Every surface that lists shops gets the rotation, not just the home
            # page. A shop buried by `sort_order, title` was buried everywhere,
            # and the lookups that read this list filter it by slug, so their
            # answer does not depend on the order.
            rotate=True,
            bucket=bucket,
        ),
        response=response,
    )


@router.get("/stores/{store_id}/sections", response_model=list[StoreSectionRead])
def get_store_sections(store_id: str, db: Session = Depends(get_db)):
    """The shelves a shop arranged, for its own page.

    Sections are per-store and deliberately not exposed as a cross-store filter:
    two shops with a "Kids" shelf do not mean the same thing by it, so allowing
    them to feed a shared filter would quietly corrupt browse results.

    Empty and inactive shelves are omitted. A shop page showing "Perfumes (0)"
    reads as abandoned, and a shelf holding only out-of-stock items is empty as
    far as a shopper is concerned — which is why visibility is judged on stock
    rather than on assignment.
    """
    store = get_store(db, store_id)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That store was not found.",
        )

    payload: list[StoreSectionRead] = []
    for section in list_sections(db, store_id):
        if not section.is_active:
            continue
        products = products_in_section(db, section.id, visible_only=True)
        if not products:
            continue
        payload.append(
            StoreSectionRead(
                id=section.id,
                title=section.title,
                slug=section.slug,
                description=section.description,
                cover_image_url=section.cover_image_url,
                sort_order=section.sort_order,
                products=serialize_catalog_products(db, products),
            )
        )
    return payload


@router.get(
    "/stores/{store_id}/sections/{section_slug}",
    response_model=StoreSectionDetailRead,
)
def get_store_section_detail(
    store_id: str,
    section_slug: str,
    db: Session = Depends(get_db),
):
    """One shelf and the shop it belongs to.

    Separate from the list endpoint so a section page fetches only its own
    products instead of every shelf in the store. Hidden shelves 404 rather
    than render empty — an unpublished section is not a public page.
    """
    store = get_store(db, store_id)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That store was not found.",
        )

    section = next(
        (
            candidate
            for candidate in list_sections(db, store_id)
            if candidate.slug == section_slug and candidate.is_active
        ),
        None,
    )
    if not section:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That section was not found.",
        )

    products = products_in_section(db, section.id, visible_only=True)
    return StoreSectionDetailRead(
        id=section.id,
        title=section.title,
        slug=section.slug,
        description=section.description,
        cover_image_url=section.cover_image_url,
        sort_order=section.sort_order,
        store=StoreRead.model_validate(store),
        products=serialize_catalog_products(db, products),
    )


@router.get("/stores/{store_id}", response_model=StoreRead)
def get_store_by_id(store_id: str, response: Response, db: Session = Depends(get_db)):
    store = cached_item(
        key=f"catalog:store:{store_id}",
        ttl_seconds=TTL_STORE_DETAIL,
        schema=StoreRead,
        loader=lambda: get_store(db, store_id),
        response=response,
    )
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That store was not found.",
        )

    return store


@router.get("/deals-hub", response_model=DealsHubRead)
def get_deals_hub_endpoint(
    db: Session = Depends(get_db),
    current_user=Depends(get_optional_current_user),
):
    user_id = current_user.id if current_user else None
    return get_deals_hub(db, user_id=user_id)


@router.get("/campaign-tags")
def get_campaign_tags():
    return [{"tag": tag, "label": label} for tag, label in PROMO_CAMPAIGN_TAGS]


@router.get("/campaigns", response_model=list[MerchandisingCampaignRead])
def get_merchandising_campaigns(
    response: Response,
    db: Session = Depends(get_db),
    featured: bool = Query(default=False),
    limit: int = Query(default=40, ge=1, le=100),
):
    cache_key = f"catalog:campaigns:live:featured={int(featured)}:limit={limit}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, TTL_PROMO_BANNERS), hit=True)
        return [MerchandisingCampaignRead.model_validate(item) for item in cached]

    items = list_public_campaigns(db, featured_only=featured, limit=limit)
    ttl = seconds_until_prices_change(db, TTL_PROMO_BANNERS)
    cache_set_json(cache_key, [item.model_dump(mode="json") for item in items], ttl)
    set_cache_control(response, ttl, hit=False)
    return items


@router.get("/campaigns/{slug}", response_model=MerchandisingCampaignDetailRead)
def get_merchandising_campaign_detail(
    slug: str,
    response: Response,
    db: Session = Depends(get_db),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    cache_key = f"catalog:campaigns:{slug}:limit={limit}:offset={offset}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, TTL_PROMO_BANNERS), hit=True)
        return MerchandisingCampaignDetailRead.model_validate(cached)

    detail = get_public_campaign_detail(db, slug, limit=limit, offset=offset)
    ttl = seconds_until_prices_change(db, TTL_PROMO_BANNERS)
    cache_set_json(cache_key, detail.model_dump(mode="json"), ttl)
    set_cache_control(response, ttl, hit=False)
    return detail


@router.get("/deal-products", response_model=list[ProductRead])
def get_deal_products(
    response: Response,
    db: Session = Depends(get_db),
    min_discount_percent: int | None = Query(default=None, ge=1, le=90),
    campaign_tag: str | None = Query(default=None, max_length=50),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    cache_key = ":".join(
        [
            "catalog",
            "deal-products",
            f"min={min_discount_percent or 'any'}",
            f"campaign={campaign_tag or 'all'}",
            f"limit={limit}",
            f"offset={offset}",
        ]
    )
    ttl = products_list_ttl(section=None, placement=None)

    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, ttl), hit=True)
        return [ProductRead.model_validate(item) for item in cached]

    serialized = list_deal_products(
        db,
        min_discount_percent=min_discount_percent,
        campaign_tag=campaign_tag,
        limit=limit,
        offset=offset,
    )
    payload = [item.model_dump(mode="json") for item in serialized]
    ttl = seconds_until_prices_change(db, ttl)
    cache_set_json(cache_key, payload, ttl)
    set_cache_control(response, ttl, hit=False)
    return serialized


@router.get("/promo-banners", response_model=list[PromoBannerRead])
def get_promo_banners(
    response: Response,
    db: Session = Depends(get_db),
    placement: str | None = Query(default=None, max_length=30),
):
    cache_key = f"catalog:promo-banners:{placement or 'all'}"
    return cached_list(
        key=cache_key,
        ttl_seconds=TTL_PROMO_BANNERS,
        schema=PromoBannerRead,
        loader=lambda: list_promo_banners(db, placement=placement),
        response=response,
    )


@router.get("/flash-sale-events/active", response_model=list[FlashSaleEventRead])
def get_active_flash_sale_events(response: Response, db: Session = Depends(get_db)):
    return cached_list(
        key="catalog:flash-sale-events:active",
        ttl_seconds=TTL_FLASH_SALE_EVENTS,
        schema=FlashSaleEventRead,
        loader=lambda: list_active_flash_sale_events(db),
        response=response,
        shorten=lambda ttl: seconds_until_prices_change(db, ttl),
    )


@router.get("/flash-sale-events/upcoming", response_model=list[FlashSaleEventRead])
def get_upcoming_flash_sale_events(response: Response, db: Session = Depends(get_db)):
    return cached_list(
        key="catalog:flash-sale-events:upcoming",
        ttl_seconds=TTL_FLASH_SALE_EVENTS,
        schema=FlashSaleEventRead,
        loader=lambda: list_upcoming_flash_sale_events(db),
        response=response,
        shorten=lambda ttl: seconds_until_prices_change(db, ttl),
    )


@router.get("/flash-sale-reminders/me", response_model=list[str])
def get_my_flash_sale_reminders(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_my_flash_sale_reminders(db, current_user)


@router.post("/flash-sale-events/{event_id}/reminder")
def post_flash_sale_reminder(
    event_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return set_flash_sale_reminder(db, current_user, event_id)


@router.delete("/flash-sale-events/{event_id}/reminder")
def delete_flash_sale_reminder(
    event_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return unset_flash_sale_reminder(db, current_user, event_id)


@router.get("/flash-sale-events/{slug}/products", response_model=list[ProductRead])
def get_flash_sale_event_products(
    slug: str,
    response: Response,
    db: Session = Depends(get_db),
):
    cache_key = f"catalog:flash-sale-events:{slug}:products"
    ttl = TTL_FLASH_SALE_EVENTS

    cached = cache_get_json(cache_key)
    if cached is not None:
        set_cache_control(response, cache_seconds_left(cache_key, ttl), hit=True)
        return [ProductRead.model_validate(item) for item in cached]

    serialized = list_flash_sale_event_products(db, slug)
    payload = [item.model_dump(mode="json") for item in serialized]
    ttl = seconds_until_prices_change(db, ttl)
    cache_set_json(cache_key, payload, ttl)
    set_cache_control(response, ttl, hit=False)
    return serialized
