"""Vendor campaign creation and management.

Vendors can create store-specific campaigns.
Security: Vendors can ONLY create/edit campaigns for their own store.
"""

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import exists, select
from sqlalchemy.orm import Session, aliased

from app.models import (
    MerchandisingCampaign,
    MerchandisingCampaignProduct,
    MerchandisingCampaignStore,
    Product,
    Store,
    User,
)
from app.services.campaign_service import campaign_is_live, derive_campaign_status
from app.services.sms_service import notify_admins_by_sms


class VendorCampaignCreate:
    """Request schema for vendor campaign creation."""

    title: str
    subtitle: str | None = None
    description: str | None = None
    banner_image_url: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    product_ids: list[str] | None = None
    eligibility_rules: dict | None = None


def get_vendor_store(db: Session, vendor_user: User) -> Store:
    """Get vendor's store. Verify vendor ownership.

    Security: Ensures user is a vendor with a store.

    Delegates to vendor_controller for both the access rule and the lookup.
    The local versions were wrong in two ways: they queried a
    `Store.owner_user_id` column that does not exist (it is `vendor_user_id`),
    raising AttributeError on every vendor campaign request, and they required
    `role == "vendor"`, locking out approved vendors whose role column still
    reads `customer` even though every other vendor endpoint serves them.
    """
    from app.controllers.vendor_controller import (
        get_vendor_store as fetch_store,
    )
    from app.controllers.vendor_controller import (
        require_vendor_access,
    )

    if not vendor_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only vendors can create campaigns.",
        )
    require_vendor_access(vendor_user)

    store = fetch_store(db, vendor_user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Vendor store not found.",
        )

    return store


#: A vendor campaign features at most this many products.
MAX_VENDOR_CAMPAIGN_PRODUCTS = 100


def _parse_when(value) -> datetime | None:
    """ISO text from the route, or a datetime; always timezone-aware."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Dates must be ISO 8601, for example 2027-01-31T09:00:00Z.",
            ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _eligible_own_products(db: Session, vendor_user: User, product_ids: list[str] | None) -> list[str]:
    """The requested products, if every one is this vendor's and live.

    BIZ-019 / D6. The endpoint wrote `product_ids` onto a model that has no
    such column (500 on every call); once working it must not let a vendor
    feature another shop's products, nor one awaiting review or suspended.
    """
    wanted = list(dict.fromkeys(pid for pid in (product_ids or []) if pid))
    if len(wanted) > MAX_VENDOR_CAMPAIGN_PRODUCTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"A campaign can feature up to {MAX_VENDOR_CAMPAIGN_PRODUCTS} products.",
        )
    if not wanted:
        return []
    eligible = set(
        db.scalars(
            select(Product.id).where(
                Product.id.in_(wanted),
                Product.vendor_user_id == vendor_user.id,
                Product.status == "active",
            )
        ).all()
    )
    refused = [pid for pid in wanted if pid not in eligible]
    if refused:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Only your own approved, live products can be featured. "
                f"Not allowed: {', '.join(refused[:5])}" + ("…" if len(refused) > 5 else "")
            ),
        )
    return wanted


def _set_campaign_products(db: Session, campaign: MerchandisingCampaign, product_ids: list[str]) -> None:
    for row in db.scalars(
        select(MerchandisingCampaignProduct).where(MerchandisingCampaignProduct.campaign_id == campaign.id)
    ).all():
        db.delete(row)
    db.flush()
    for index, product_id in enumerate(product_ids):
        db.add(MerchandisingCampaignProduct(campaign_id=campaign.id, product_id=product_id, sort_order=index))


def _campaign_product_ids(db: Session, campaign_id) -> list[str]:
    return list(
        db.scalars(
            select(MerchandisingCampaignProduct.product_id)
            .where(MerchandisingCampaignProduct.campaign_id == campaign_id)
            .order_by(MerchandisingCampaignProduct.sort_order)
        ).all()
    )


def _unique_slug(db: Session, title: str) -> str:
    base = "".join(ch if ch.isalnum() else "-" for ch in title.lower()).strip("-")[:70] or "campaign"
    slug = base
    while db.scalar(select(MerchandisingCampaign.id).where(MerchandisingCampaign.slug == slug)):
        slug = f"{base}-{uuid.uuid4().hex[:6]}"
    return slug


def create_vendor_campaign(
    db: Session,
    vendor_user: User,
    payload: VendorCampaignCreate,
) -> dict:
    """Create a campaign for vendor's store.

    Security: Campaign is automatically assigned to vendor's store only.
    Vendor cannot create campaigns for other stores.
    """
    store = get_vendor_store(db, vendor_user)

    starts_at, ends_at = _parse_when(payload.starts_at), _parse_when(payload.ends_at)
    if starts_at and ends_at and ends_at < starts_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="End time must be after start time.",
        )
    product_ids = _eligible_own_products(db, vendor_user, payload.product_ids)

    campaign = MerchandisingCampaign(
        id=uuid.uuid4(),
        slug=_unique_slug(db, payload.title),
        title=payload.title,
        subtitle=payload.subtitle,
        description=payload.description,
        banner_image_url=payload.banner_image_url,
        starts_at=starts_at,
        ends_at=ends_at,
        status="draft",
        is_active=True,
        visibility="public",
        eligibility_rules=payload.eligibility_rules,
    )

    db.add(campaign)
    db.flush()
    _set_campaign_products(db, campaign, product_ids)

    # Assign to vendor's store only (Security: locked to this store)
    campaign_store = MerchandisingCampaignStore(
        campaign_id=campaign.id,
        store_id=store.id,
    )
    db.add(campaign_store)
    db.commit()

    # It waits as a draft until ODOS approves it, so someone has to know it is there.
    notify_admins_by_sms(
        db,
        feature="promotions",
        message=f"ODOS: {store.title} made a campaign, {campaign.title}. Review it in the admin panel under Campaigns.",
    )

    return {
        "id": str(campaign.id),
        "slug": campaign.slug,
        "title": campaign.title,
        "status": campaign.status,
        "store_id": store.id,
        "message": "Campaign created! Once approved by ODOS team, it will be visible to customers.",
    }


def _created_by(store: Store):
    """Campaigns this shop made itself.

    ODOS links shops to its own campaigns the same way, and being featured in one is no
    right to read or rewrite it. Older rows don't say who made them, but a shop's own
    are linked to it alone.
    """
    others = aliased(MerchandisingCampaignStore)
    return (
        select(MerchandisingCampaign)
        .join(
            MerchandisingCampaignStore,
            MerchandisingCampaign.id == MerchandisingCampaignStore.campaign_id,
        )
        .where(
            MerchandisingCampaignStore.store_id == store.id,
            MerchandisingCampaign.made_by_odos.is_(False),
            MerchandisingCampaign.allow_vendor_opt_in.is_(False),
            MerchandisingCampaign.include_entire_marketplace.is_(False),
            ~exists().where(
                others.campaign_id == MerchandisingCampaign.id, others.store_id != store.id
            ),
        )
    )


def _own_campaign(db: Session, store: Store, campaign_id: str) -> MerchandisingCampaign:
    try:
        key = uuid.UUID(campaign_id)
    except ValueError:
        key = None
    campaign = key and db.scalar(_created_by(store).where(MerchandisingCampaign.id == key))
    if not campaign:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found.")
    return campaign


def list_vendor_campaigns(
    db: Session,
    vendor_user: User,
) -> list[dict]:
    """List all campaigns created by this vendor.

    Security: Only shows vendor's own campaigns.
    """
    store = get_vendor_store(db, vendor_user)

    campaigns = db.scalars(
        _created_by(store).order_by(MerchandisingCampaign.created_at.desc())
    ).all()

    now = datetime.now(UTC)
    return [
        {
            "id": str(c.id),
            "slug": c.slug,
            "title": c.title,
            "status": derive_campaign_status(c, now=now),
            "starts_at": c.starts_at.isoformat() if c.starts_at else None,
            "ends_at": c.ends_at.isoformat() if c.ends_at else None,
            "is_live": campaign_is_live(c, now=now),
            "product_count": len(_campaign_product_ids(db, c.id)),
        }
        for c in campaigns
    ]


def get_vendor_campaign(
    db: Session,
    vendor_user: User,
    campaign_id: str,
) -> dict:
    """Get details of a vendor's campaign.

    Security: Vendor can only access their own campaign.
    """
    store = get_vendor_store(db, vendor_user)

    campaign = _own_campaign(db, store, campaign_id)

    now = datetime.now(UTC)
    return {
        "id": str(campaign.id),
        "slug": campaign.slug,
        "title": campaign.title,
        "subtitle": campaign.subtitle,
        "description": campaign.description,
        "banner_image_url": campaign.banner_image_url,
        "status": derive_campaign_status(campaign, now=now),
        "starts_at": campaign.starts_at.isoformat() if campaign.starts_at else None,
        "ends_at": campaign.ends_at.isoformat() if campaign.ends_at else None,
        "product_ids": _campaign_product_ids(db, campaign.id),
        "eligibility_rules": campaign.eligibility_rules,
        "is_live": campaign_is_live(campaign, now=now),
    }


def update_vendor_campaign(
    db: Session,
    vendor_user: User,
    campaign_id: str,
    payload: VendorCampaignCreate,
) -> dict:
    """Update a vendor's campaign.

    Security: Vendor can only update their own campaign.
    Only draft campaigns can be edited.
    """
    store = get_vendor_store(db, vendor_user)

    campaign = _own_campaign(db, store, campaign_id)

    # Only allow editing draft campaigns
    if campaign.status != "draft":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Can only edit draft campaigns. Once submitted, campaigns cannot be changed.",
        )

    # Update fields
    campaign.title = payload.title
    campaign.subtitle = payload.subtitle
    campaign.description = payload.description
    campaign.banner_image_url = payload.banner_image_url
    starts_at, ends_at = _parse_when(payload.starts_at), _parse_when(payload.ends_at)
    if starts_at and ends_at and ends_at < starts_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="End time must be after start time.",
        )
    campaign.starts_at = starts_at
    campaign.ends_at = ends_at
    _set_campaign_products(db, campaign, _eligible_own_products(db, vendor_user, payload.product_ids))
    campaign.eligibility_rules = payload.eligibility_rules

    db.commit()

    return {
        "id": str(campaign.id),
        "title": campaign.title,
        "status": campaign.status,
        "message": "Campaign updated successfully!",
    }
