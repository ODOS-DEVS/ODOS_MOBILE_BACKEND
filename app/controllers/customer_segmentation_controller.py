"""Customer segmentation controller."""

import csv
import io

from sqlalchemy.orm import Session

from app.core.auth import require_admin
from app.models import User
from app.services.customer_segmentation_service import (
    CustomerSegment,
    CustomerSegmentationService,
)


def get_customer_profile(
    db: Session,
    current_user: User,
    user_id: str,
    *,
    include_contact: bool = False,
) -> dict:
    """Get customer profile with segmentation data."""
    require_admin(current_user)

    profile = CustomerSegmentationService.get_customer_profile(db, user_id)

    if not profile:
        return {
            "success": False,
            "message": "User not found",
        }

    return {
        "success": True,
        "profile": {
            "user_id": profile.user_id,
            "email": profile.email if include_contact else None,
            "name": profile.name if include_contact else None,
            "segment": profile.segment.value,
            "lifetime_spend": profile.lifetime_spend,
            "total_orders": profile.total_orders,
            "days_since_last_purchase": profile.days_since_last_purchase,
            "average_order_value": profile.average_order_value,
            "purchase_frequency_days": profile.purchase_frequency_days,
            "engagement_score": profile.engagement_score,
            "churn_risk_score": profile.churn_risk_score,
        },
    }


def get_segment_members(
    db: Session,
    current_user: User,
    segment: str,
    limit: int = 100,
    *,
    include_contact: bool = False,
) -> dict:
    """Get all members of a customer segment.

    Names and e-mail addresses only with `include_contact` (the caller holds
    `users.view_sensitive_information`); otherwise rows are pseudonymous.
    """
    require_admin(current_user)

    try:
        segment_enum = CustomerSegment[segment.upper()]
    except KeyError:
        return {
            "success": False,
            "message": f"Invalid segment: {segment}",
        }

    profiles = CustomerSegmentationService.get_segment_users(db, segment_enum, limit=limit)

    return {
        "success": True,
        "segment": segment,
        "count": len(profiles),
        "members": [
            {
                "user_id": p.user_id,
                "email": p.email if include_contact else None,
                "name": p.name if include_contact else None,
                "lifetime_spend": p.lifetime_spend,
                "total_orders": p.total_orders,
                "engagement_score": p.engagement_score,
            }
            for p in profiles
        ],
    }


def get_segment_statistics(
    db: Session,
    current_user: User,
    segment: str,
) -> dict:
    """Get statistics for a segment."""
    require_admin(current_user)

    try:
        segment_enum = CustomerSegment[segment.upper()]
    except KeyError:
        return {
            "success": False,
            "message": f"Invalid segment: {segment}",
        }

    stats = CustomerSegmentationService.get_segment_statistics(db, segment_enum)

    return {
        "success": True,
        "statistics": stats,
    }


def get_all_segments_overview(
    db: Session,
    current_user: User,
) -> dict:
    """Get overview statistics for all segments."""
    require_admin(current_user)

    all_segments = [
        CustomerSegment.NEW,
        CustomerSegment.ACTIVE,
        CustomerSegment.AT_RISK,
        CustomerSegment.DORMANT,
        CustomerSegment.VIP,
        CustomerSegment.HIGH_CHURN_RISK,
    ]

    segments_overview = []
    for segment in all_segments:
        stats = CustomerSegmentationService.get_segment_statistics(db, segment)
        segments_overview.append(stats)

    total_users = sum(seg["user_count"] for seg in segments_overview)
    total_spend = sum(seg["avg_lifetime_spend"] * seg["user_count"] for seg in segments_overview)

    return {
        "success": True,
        "total_users": total_users,
        "total_lifetime_spend": round(total_spend, 2),
        "segments": segments_overview,
    }


def get_churn_risk_users(
    db: Session,
    current_user: User,
    threshold: float = 0.7,
    limit: int = 100,
    *,
    include_contact: bool = False,
) -> dict:
    """Get users at high risk of churning."""
    require_admin(current_user)

    if not (0 <= threshold <= 1):
        return {
            "success": False,
            "message": "Threshold must be between 0 and 1",
        }

    profiles = CustomerSegmentationService.get_churn_risk_users(db, threshold=threshold)

    return {
        "success": True,
        "threshold": threshold,
        "count": len(profiles),
        "users": [
            {
                "user_id": p.user_id,
                "email": p.email if include_contact else None,
                "name": p.name if include_contact else None,
                "churn_risk_score": p.churn_risk_score,
                "days_since_last_purchase": p.days_since_last_purchase,
                "lifetime_spend": p.lifetime_spend,
                "segment": p.segment.value,
            }
            for p in profiles[:limit]
        ],
    }


def _plain_cell(value: str | None) -> str:
    """People choose their own names, and a spreadsheet runs a cell that starts like a sum."""
    text = value or ""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def export_segment_for_campaign(
    db: Session,
    current_user: User,
    segment: str,
) -> dict:
    """Export segment data for email campaign."""
    require_admin(current_user)

    try:
        segment_enum = CustomerSegment[segment.upper()]
    except KeyError:
        return {
            "success": False,
            "message": f"Invalid segment: {segment}",
        }

    profiles = CustomerSegmentationService.get_segment_users(db, segment_enum, limit=10000)

    # Format for email campaign import
    emails = [p.email for p in profiles]
    sheet = io.StringIO()
    rows = csv.writer(sheet, lineterminator="\n")
    rows.writerow(["email", "name", "segment", "lifetime_spend", "churn_risk"])
    for p in profiles:
        rows.writerow([_plain_cell(p.email), _plain_cell(p.name), segment, p.lifetime_spend, p.churn_risk_score])

    return {
        "success": True,
        "segment": segment,
        "count": len(profiles),
        "emails": emails,
        "csv": sheet.getvalue(),
    }
