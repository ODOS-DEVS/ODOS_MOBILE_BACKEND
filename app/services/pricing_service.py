"""Centralized product and cart pricing for ODOS checkout."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import FlashSaleEvent, FlashSaleEventProduct, Product
from app.models.catalog import MerchandisingCampaign, MerchandisingCampaignOptIn
from app.schemas.order import OrderItemCreate
from app.services.finance_math import round_money


@dataclass(slots=True)
class EffectiveProductPrice:
    product_id: str
    regular_price: float
    sale_price: float
    compare_at_price: float | None
    is_on_sale: bool
    is_flash_sale: bool
    flash_event_id: str | None
    flash_event_slug: str | None
    flash_event_title: str | None
    flash_sale_ends_at: datetime | None
    flash_stock_limit: int | None
    flash_units_remaining: int | None
    flash_max_per_user: int | None
    savings_amount: float
    discount_label: str | None
    #: True when a live campaign's approved price is what the shopper pays. Kept distinct from
    #: `is_flash_sale` so a campaign deal is never reported as a flash sale.
    is_campaign_price: bool = False
    campaign_slug: str | None = None
    campaign_title: str | None = None
    #: True when a private negotiated agreement set this price. The agreement id
    #: is carried so order creation knows which row to consume.
    is_negotiated_price: bool = False
    negotiated_agreement_id: object | None = None
    negotiated_reference: str | None = None


def _is_within_sale_window(
    *,
    starts_at: datetime | None,
    ends_at: datetime | None,
    now: datetime,
) -> bool:
    if starts_at and starts_at > now:
        return False
    return not (ends_at and ends_at < now)


def _build_discount_label(compare_at: float, sale: float) -> str | None:
    if compare_at <= sale or compare_at <= 0:
        return None
    percent = round(((compare_at - sale) / compare_at) * 100)
    if percent > 0:
        return f"{percent}% off"
    return None


def get_flash_sale_context_map(
    db: Session,
    product_ids: list[str],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, object]]:
    if not product_ids:
        return {}

    current = now or datetime.now(UTC)
    rows = db.execute(
        select(
            FlashSaleEventProduct.product_id,
            FlashSaleEventProduct.flash_sale_price,
            FlashSaleEventProduct.flash_sale_old_price,
            FlashSaleEventProduct.stock_limit,
            FlashSaleEventProduct.units_sold,
            FlashSaleEventProduct.max_per_user,
            FlashSaleEvent.id,
            FlashSaleEvent.ends_at,
            FlashSaleEvent.slug,
            FlashSaleEvent.title,
        )
        .join(FlashSaleEvent, FlashSaleEvent.id == FlashSaleEventProduct.event_id)
        .where(
            FlashSaleEventProduct.product_id.in_(product_ids),
            # A product listed in a sale before its price is agreed has no flash price yet.
            FlashSaleEventProduct.flash_sale_price.is_not(None),
            FlashSaleEvent.is_active.is_(True),
            or_(FlashSaleEvent.starts_at.is_(None), FlashSaleEvent.starts_at <= current),
            FlashSaleEvent.ends_at > current,
        )
        # In two sales at once, the shopper gets the better price, as with campaigns.
        .order_by(FlashSaleEventProduct.flash_sale_price.asc(), FlashSaleEvent.ends_at.asc())
    ).all()

    context: dict[str, dict[str, object]] = {}
    for product_id, flash_price, flash_old_price, stock_limit, units_sold, each, event_id, ends_at, slug, title in rows:
        if product_id in context:
            continue
        # A stock-limited flash item that has sold through its allocation is no
        # longer a flash deal — fall back to regular pricing for it rather than
        # exposing a price nobody can actually get.
        if stock_limit is not None and units_sold >= stock_limit:
            continue
        remaining = (stock_limit - units_sold) if stock_limit is not None else None
        context[product_id] = {
            "flash_sale_price": flash_price,
            "flash_sale_old_price": flash_old_price,
            "event_id": str(event_id),
            "ends_at": ends_at,
            "slug": slug,
            "title": title,
            "stock_limit": stock_limit,
            "units_remaining": remaining,
            "max_per_user": each,
        }
    return context


def get_campaign_price_map(
    db: Session,
    product_ids: list[str],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, object]]:
    """The approved campaign price for each product, from campaigns running right now.

    A campaign price is a real price, not a label on one page. A shopper shown 350 on the
    campaign page and charged 450 at checkout has been misled, so this has to reach the same
    resolver the cart uses rather than being painted on at the end.

    Only approved nominations in live campaigns count. The window is checked in SQL rather
    than through `campaign_service.campaign_is_live` to keep this module free of a controller
    import, and the conditions are the same ones that decide whether the campaign is public:
    active, public, out of draft, started, not ended.

    Where a product is approved in two overlapping campaigns the cheapest wins — the shopper
    gets the better of two offers they were genuinely shown.
    """
    if not product_ids:
        return {}

    current = now or datetime.now(UTC)
    rows = db.execute(
        select(
            MerchandisingCampaignOptIn.product_id,
            MerchandisingCampaignOptIn.proposed_price,
            MerchandisingCampaignOptIn.proposed_old_price,
            MerchandisingCampaign.slug,
            MerchandisingCampaign.title,
            MerchandisingCampaign.ends_at,
        )
        .join(
            MerchandisingCampaign,
            MerchandisingCampaign.id == MerchandisingCampaignOptIn.campaign_id,
        )
        .where(
            MerchandisingCampaignOptIn.product_id.in_(product_ids),
            MerchandisingCampaignOptIn.status == "approved",
            MerchandisingCampaignOptIn.proposed_price.is_not(None),
            MerchandisingCampaign.is_active.is_(True),
            MerchandisingCampaign.visibility == "public",
            MerchandisingCampaign.status.notin_(["draft", "archived", "ended"]),
            or_(
                MerchandisingCampaign.starts_at.is_(None),
                MerchandisingCampaign.starts_at <= current,
            ),
            or_(
                MerchandisingCampaign.ends_at.is_(None),
                MerchandisingCampaign.ends_at >= current,
            ),
        )
    ).all()

    best: dict[str, dict[str, object]] = {}
    for product_id, price, old_price, slug, title, ends_at in rows:
        if price is None:
            continue
        existing = best.get(product_id)
        if existing is not None and float(existing["campaign_price"]) <= float(price):
            continue
        best[product_id] = {
            "campaign_price": float(price),
            "campaign_old_price": float(old_price) if old_price is not None else None,
            "campaign_slug": slug,
            "campaign_title": title,
            "campaign_ends_at": ends_at,
        }
    return best


def seconds_until_prices_change(db: Session, at_most: int) -> int:
    """How long a price may be kept: no longer than the next sale or campaign to start or end.

    A price held past that point is one checkout refuses, however often the
    shopper refreshes.
    """
    now = datetime.now(UTC)
    soon = now + timedelta(seconds=at_most)
    moments = [
        db.scalar(select(func.min(column)).where(live, column > now, column < soon))
        for model, live in (
            (FlashSaleEvent, FlashSaleEvent.is_active.is_(True)),
            (MerchandisingCampaign, MerchandisingCampaign.is_active.is_(True)),
        )
        for column in (model.starts_at, model.ends_at)
    ]
    # Rounded down: a cache that can't hold less than a second then holds nothing.
    return min([at_most, *(int((moment - now).total_seconds()) for moment in moments if moment)])


def resolve_effective_product_price(
    product: Product,
    *,
    flash_context: dict[str, object] | None = None,
    campaign_context: dict[str, object] | None = None,
    negotiated_context: dict[str, object] | None = None,
    now: datetime | None = None,
) -> EffectiveProductPrice:
    current = now or datetime.now(UTC)
    catalog_price = float(product.price)
    regular = float(product.regular_price if product.regular_price is not None else product.price)
    compare_at = float(product.old_price) if product.old_price is not None else None

    flash_price = None
    flash_old_price = None
    flash_ends_at = None
    flash_event_id = None
    flash_slug = None
    flash_title = None
    flash_stock_limit = None
    flash_units_remaining = None
    flash_max_per_user = None
    is_flash_sale = False

    if flash_context:
        raw_flash_price = flash_context.get("flash_sale_price")
        # A flash price only applies while it is a discount. A vendor who later
        # drops the shelf price below it would otherwise have the "sale"
        # charge MORE than the shelf, advertised as a percentage off (BIZ-010,
        # decision D6). Same rule campaign pricing already follows below.
        if raw_flash_price is not None and float(raw_flash_price) >= catalog_price:
            raw_flash_price = None
        if raw_flash_price is not None:
            flash_price = float(raw_flash_price)
            flash_old_price = (
                float(flash_context["flash_sale_old_price"])
                if flash_context.get("flash_sale_old_price") is not None
                else compare_at or regular
            )
            flash_ends_at = flash_context.get("ends_at")  # type: ignore[assignment]
            flash_event_id = flash_context.get("event_id")  # type: ignore[assignment]
            flash_slug = str(flash_context.get("slug") or "")
            flash_title = str(flash_context.get("title") or "")
            flash_stock_limit = flash_context.get("stock_limit")  # type: ignore[assignment]
            flash_units_remaining = flash_context.get("units_remaining")  # type: ignore[assignment]
            flash_max_per_user = flash_context.get("max_per_user")  # type: ignore[assignment]
            is_flash_sale = True
            catalog_price = flash_price
            compare_at = flash_old_price
            regular = flash_old_price

    # Campaign pricing. Applied after flash so the two can coexist: whichever is genuinely
    # cheaper is what the shopper pays, because both were advertised to them.
    is_campaign_price = False
    campaign_slug = None
    campaign_title = None
    if campaign_context:
        raw_campaign_price = campaign_context.get("campaign_price")
        if raw_campaign_price is not None:
            campaign_price = float(raw_campaign_price)
            if campaign_price < catalog_price:
                reference = compare_at or regular or catalog_price
                catalog_price = campaign_price
                compare_at = max(reference, campaign_price) if reference else None
                is_campaign_price = True
                campaign_slug = str(campaign_context.get("campaign_slug") or "") or None
                campaign_title = str(campaign_context.get("campaign_title") or "") or None
                # Not sold at the flash price, so its clock, stock and per-shopper limit don't apply.
                is_flash_sale = False
                flash_ends_at = flash_event_id = flash_slug = flash_title = None
                flash_stock_limit = flash_units_remaining = flash_max_per_user = None

    # A privately agreed price is applied last and replaces the public one.
    # `resolve_cart_line_prices` leaves it out for a line that asks for a public
    # price that has since dropped below it.
    is_negotiated_price = False
    negotiated_agreement_id = None
    negotiated_reference = None
    if negotiated_context:
        raw_agreed = negotiated_context.get("agreed_unit_price")
        if raw_agreed is not None:
            agreed = float(raw_agreed)
            reference_price = float(negotiated_context.get("listed_unit_price") or 0) or regular
            catalog_price = agreed
            compare_at = reference_price if reference_price > agreed else None
            is_negotiated_price = True
            negotiated_agreement_id = negotiated_context.get("agreement_id")
            negotiated_reference = negotiated_context.get("reference")

    sale_window_active = _is_within_sale_window(
        starts_at=product.sale_starts_at,
        ends_at=product.sale_ends_at,
        now=current,
    )
    is_on_sale = is_campaign_price
    if not is_flash_sale and sale_window_active:
        if compare_at is not None and compare_at > catalog_price:
            is_on_sale = True
        elif product.old_price is not None and float(product.old_price) > catalog_price:
            is_on_sale = True
            compare_at = float(product.old_price)
    elif not is_flash_sale and compare_at is not None and compare_at > catalog_price:
        is_on_sale = True

    savings = 0.0
    if compare_at is not None and compare_at > catalog_price:
        savings = round_money(compare_at - catalog_price)

    # The stored label describes the shelf price against its own RRP. Once a flash sale or a
    # campaign has replaced the price, that sentence is about numbers the shopper is no longer
    # being offered — a product reduced to 180 from 260 was still advertising "4% off" — so an
    # overridden price always gets a freshly computed label.
    if is_flash_sale or is_campaign_price or is_negotiated_price:
        label = _build_discount_label(compare_at, catalog_price) if compare_at is not None else None
    else:
        label = product.discount
        if not label and compare_at is not None:
            label = _build_discount_label(compare_at, catalog_price)

    return EffectiveProductPrice(
        product_id=product.id,
        regular_price=regular,
        sale_price=catalog_price,
        compare_at_price=compare_at,
        is_on_sale=is_on_sale or is_flash_sale,
        is_flash_sale=is_flash_sale,
        flash_event_id=flash_event_id,  # type: ignore[arg-type]
        flash_event_slug=flash_slug,
        flash_event_title=flash_title,
        flash_sale_ends_at=flash_ends_at,  # type: ignore[arg-type]
        flash_stock_limit=flash_stock_limit,  # type: ignore[arg-type]
        flash_units_remaining=flash_units_remaining,  # type: ignore[arg-type]
        flash_max_per_user=flash_max_per_user,  # type: ignore[arg-type]
        savings_amount=savings,
        discount_label=label,
        is_campaign_price=is_campaign_price,
        campaign_slug=campaign_slug,
        campaign_title=campaign_title,
        is_negotiated_price=is_negotiated_price,
        negotiated_agreement_id=negotiated_agreement_id,
        negotiated_reference=negotiated_reference,
    )


#: One line of a cart: the product, its colour and its size. A price agreed for
#: the red one says nothing about the blue one, so prices are never looked up by
#: product alone.
LineKey = tuple[str, str | None, str | None]


def line_key(item) -> LineKey:
    return (
        item.product_id,
        getattr(item, "selected_color", None) or None,
        getattr(item, "selected_size", None) or None,
    )


def get_negotiated_price_map(
    db: Session,
    items: list[OrderItemCreate],
    user_id,
    public: dict[str, EffectiveProductPrice] | None = None,
) -> dict[LineKey, dict[str, object]]:
    """This shopper's live agreements for the lines they are buying.

    Looked up from the authenticated user id and the product, never from
    anything in the request body. There is no agreement reference to forge,
    borrow or repoint: a shopper who has not negotiated simply has no row, and
    one who negotiated a different variant fails the variant check below.

    A line asking for more units than were agreed is refused outright rather
    than silently falling back to the list price — the shopper built that cart
    expecting the negotiated figure, and charging them list without saying so
    is the same failure as charging them list after showing them a discount.

    `public` is what anyone pays today. When a sale has taken it below the
    agreed price and the shopper asks for the sale price, they get it, and
    keep their agreement.
    """
    if not items or user_id is None:
        return {}

    from app.models.negotiation import NegotiationAgreement
    from app.services.negotiation_service import live_agreement_for

    # Most carts hold nothing that was negotiated. One look instead of one per line.
    negotiated = set(
        db.scalars(
            select(NegotiationAgreement.product_id).where(
                NegotiationAgreement.customer_user_id == user_id,
                NegotiationAgreement.product_id.in_({item.product_id for item in items}),
            )
        )
    )

    resolved: dict[LineKey, dict[str, object]] = {}
    # Units already claimed against each agreement by earlier lines. The cap
    # is per agreement, not per line: splitting 4 units into two lines of 2
    # used to buy all four at a price agreed for 2 (BIZ-008).
    claimed: dict[object, int] = {}
    for item in items:
        if item.product_id not in negotiated:
            continue
        agreement = live_agreement_for(
            db,
            customer_user_id=user_id,
            product_id=item.product_id,
            selected_color=item.selected_color,
            selected_size=item.selected_size,
        )
        if agreement is None:
            continue
        today = (public or {}).get(item.product_id)
        if (
            today
            and today.sale_price < float(agreement.agreed_unit_price)
            and abs(item.unit_price - today.sale_price) <= 0.01
        ):
            continue
        claimed[agreement.id] = claimed.get(agreement.id, 0) + int(item.quantity)
        if claimed[agreement.id] > agreement.quantity:
            raise ValueError(
                f"Your agreed price covers {agreement.quantity} of "
                f"{item.title}. Reduce the quantity or negotiate again."
            )
        resolved[line_key(item)] = {
            "agreement_id": agreement.id,
            "reference": agreement.reference,
            "agreed_unit_price": float(agreement.agreed_unit_price),
            "listed_unit_price": float(agreement.listed_unit_price),
            "quantity": agreement.quantity,
        }
    return resolved


def resolve_cart_line_prices(
    db: Session,
    items: list[OrderItemCreate],
    *,
    user_id=None,
) -> dict[LineKey, EffectiveProductPrice]:
    product_ids = [item.product_id for item in items]
    if not product_ids:
        return {}

    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(product_ids))).all()
    }
    flash_map = get_flash_sale_context_map(db, product_ids)
    # The cart has to price a campaign product the same way the campaign page showed it.
    campaign_map = get_campaign_price_map(db, product_ids)
    now = datetime.now(UTC)
    public = {
        product.id: resolve_effective_product_price(
            product,
            flash_context=flash_map.get(product.id),
            campaign_context=campaign_map.get(product.id),
            now=now,
        )
        for product in products.values()
    }
    negotiated_map = get_negotiated_price_map(db, items, user_id, public)

    resolved: dict[LineKey, EffectiveProductPrice] = {}
    for item in items:
        product = products.get(item.product_id)
        if not product:
            continue
        key = line_key(item)
        agreed = negotiated_map.get(key)
        resolved[key] = (
            resolve_effective_product_price(product, negotiated_context=agreed, now=now)
            if agreed
            else public[product.id]
        )
    return resolved


def compute_server_subtotal(
    db: Session,
    items: list[OrderItemCreate],
    *,
    user_id=None,
) -> tuple[float, dict[LineKey, EffectiveProductPrice]]:
    resolved = resolve_cart_line_prices(db, items, user_id=user_id)
    subtotal = 0.0
    for item in items:
        pricing = resolved.get(line_key(item))
        if not pricing:
            raise ValueError(
                # Named, not identified: the internal id means nothing to a
                # shopper and should not be echoed back (BIZ-004 follow-up).
                f"{(item.title or '').strip() or 'An item in your bag'} is no longer available."
            )
        subtotal += pricing.sale_price * item.quantity
    return round_money(subtotal), resolved
