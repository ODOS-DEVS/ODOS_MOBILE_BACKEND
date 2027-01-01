"""Browse products with vendor-approved or flash-sale discounts."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.controllers.catalog_controller import (
    _get_live_flash_event_product_ids,
    serialize_catalog_products,
)
from app.models import Product
from app.models.catalog import MerchandisingCampaignOptIn
from app.services.inventory_service import customer_visible_product_filters
from app.services.pricing_service import (
    get_campaign_price_map,
    get_flash_sale_context_map,
    resolve_effective_product_price,
)


def _discount_percent(compare_at: float, sale_price: float) -> float:
    if compare_at <= sale_price or compare_at <= 0:
        return 0.0
    return ((compare_at - sale_price) / compare_at) * 100.0


def list_deal_products(
    db: Session,
    *,
    min_discount_percent: int | None = None,
    campaign_tag: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> list:
    """Return products on sale where the vendor (or approved flash event) set the discount."""
    now = datetime.now(UTC)
    normalized_campaign = (campaign_tag or "").strip() or None
    min_discount = max(min_discount_percent or 0, 0)
    safe_limit = max(1, min(limit, 100))
    safe_offset = max(offset, 0)

    statement = select(Product).where(
        customer_visible_product_filters(),
        or_(
            Product.old_price > Product.price,
            Product.id.in_(_get_live_flash_event_product_ids(db)),
            Product.id.in_(
                select(MerchandisingCampaignOptIn.product_id).where(
                    MerchandisingCampaignOptIn.status == "approved",
                    MerchandisingCampaignOptIn.proposed_price.is_not(None),
                )
            ),
        ),
    )
    if normalized_campaign:
        statement = statement.where(Product.placement_tags.contains([normalized_campaign]))
    candidates = db.scalars(statement.order_by(Product.updated_at.desc()).limit(500)).all()

    product_ids = [product.id for product in candidates]
    flash_context_map = get_flash_sale_context_map(db, product_ids, now=now)
    campaign_map = get_campaign_price_map(db, product_ids, now=now)

    scored: list[tuple[float, Product]] = []
    for product in candidates:
        pricing = resolve_effective_product_price(
            product,
            flash_context=flash_context_map.get(product.id),
            campaign_context=campaign_map.get(product.id),
            now=now,
        )
        if not pricing.is_on_sale and not pricing.is_flash_sale:
            continue

        compare_at = pricing.compare_at_price
        if compare_at is None:
            continue

        percent_off = _discount_percent(compare_at, pricing.sale_price)
        if percent_off <= 0:
            continue
        if min_discount > 0 and percent_off < min_discount:
            continue

        scored.append((percent_off, product))

    scored.sort(key=lambda item: (item[0], item[1].updated_at), reverse=True)
    page = [product for _, product in scored[safe_offset : safe_offset + safe_limit]]
    return serialize_catalog_products(db, page)
