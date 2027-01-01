"""Vendor campaign management endpoints.

Vendors can create and manage store-specific campaigns.
All operations are scoped to the vendor's own store.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy.orm import Session

from app.controllers.vendor_campaigns_controller import (
    VendorCampaignCreate,
    create_vendor_campaign,
    get_vendor_campaign,
    list_vendor_campaigns,
    update_vendor_campaign,
)
from app.core.auth import get_current_user
from app.core.database import get_db
from app.models import User
from app.services.image_host_policy import validate_image_url

router = APIRouter(prefix="/vendor/campaigns", tags=["vendor-campaigns"])


class CreateCampaignRequest(BaseModel):
    """Request to create a store campaign."""

    title: str = Field(min_length=1, max_length=120)
    subtitle: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    banner_image_url: Annotated[str | None, AfterValidator(validate_image_url)] = Field(
        default=None, max_length=500
    )
    starts_at: str | None = None  # ISO format datetime
    ends_at: str | None = None
    product_ids: list[str] | None = None
    eligibility_rules: dict | None = None


@router.get("")
def list_my_campaigns(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all campaigns you've created for your store.

    **Security:** Only shows your campaigns.
    """
    return list_vendor_campaigns(db, current_user)


@router.post("")
def create_my_campaign(
    payload: CreateCampaignRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a new campaign for your store.

    **How it works:**
    1. You create a campaign
    2. ODOS team reviews it
    3. Once approved, it appears in the app

    **You can set:**
    - Title & description
    - Banner image
    - Which products to feature
    - Start/end dates (for limited-time campaigns)
    - Eligibility rules (e.g., "only for first-time buyers")

    **Security:** Campaign is automatically assigned to YOUR store only.
    You cannot create campaigns for other stores.
    """
    try:
        payload_dict = {
            "title": payload.title,
            "subtitle": payload.subtitle,
            "description": payload.description,
            "banner_image_url": payload.banner_image_url,
            "starts_at": payload.starts_at,
            "ends_at": payload.ends_at,
            "product_ids": payload.product_ids,
            "eligibility_rules": payload.eligibility_rules,
        }
        campaign_create = VendorCampaignCreate()
        for key, value in payload_dict.items():
            setattr(campaign_create, key, value)

        return create_vendor_campaign(db, current_user, campaign_create)
    except ValueError as exc:
        # `from exc` keeps the original traceback attached, so a validation
        # failure is distinguishable from a fault inside this handler.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.get("/{campaign_id}")
def get_my_campaign(
    campaign_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get details of one of your campaigns.

    **Security:** You can only access campaigns from your store.
    """
    return get_vendor_campaign(db, current_user, campaign_id)


@router.put("/{campaign_id}")
def update_my_campaign(
    campaign_id: str,
    payload: CreateCampaignRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update a campaign you created.

    **Restrictions:**
    - Can only edit DRAFT campaigns
    - Once submitted for review, cannot be changed
    - Create a new campaign if you want to try something different

    **Security:** You can only edit your own campaigns.
    """
    try:
        payload_dict = {
            "title": payload.title,
            "subtitle": payload.subtitle,
            "description": payload.description,
            "banner_image_url": payload.banner_image_url,
            "starts_at": payload.starts_at,
            "ends_at": payload.ends_at,
            "product_ids": payload.product_ids,
            "eligibility_rules": payload.eligibility_rules,
        }
        campaign_create = VendorCampaignCreate()
        for key, value in payload_dict.items():
            setattr(campaign_create, key, value)

        return update_vendor_campaign(db, current_user, campaign_id, campaign_create)
    except ValueError as exc:
        # `from exc` keeps the original traceback attached, so a validation
        # failure is distinguishable from a fault inside this handler.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
