"""Customer segmentation routes."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.controllers.customer_segmentation_controller import (
    export_segment_for_campaign,
    get_all_segments_overview,
    get_churn_risk_users,
    get_customer_profile,
    get_segment_members,
    get_segment_statistics,
)
from app.core.admin_permissions import require_permission
from app.core.database import get_db
from app.models import User
from app.services.admin_rbac import has_permission

router = APIRouter(prefix="/customer-segmentation", tags=["customer-segmentation"])

# Every route here used to take any signed-in user and rely on a bare
# `require_admin` in the controller, so any administrator -- a support agent
# included -- could pull segment member lists and a 10 000-row customer e-mail
# export (SEC-001). Now:
#
#   * aggregates (overview, segment stats)         -> analytics.view
#   * per-person rows (members, churn list, one    -> analytics.view or users.view;
#     customer's profile)                             names/e-mails only with
#                                                     users.view_sensitive_information
#   * the campaign export (bulk e-mails as CSV)    -> users.export, a deliberately
#                                                     unassigned sensitive permission
RequireAnalyticsView = Depends(require_permission("analytics.view"))
RequireCustomerRows = Depends(require_permission("analytics.view", "users.view"))
RequireCustomerExport = Depends(require_permission("users.export"))


def _may_see_contact_details(db: Session, user: User) -> bool:
    return has_permission(db, user, "users.view_sensitive_information")


@router.get("/user/{user_id}")
def get_user_profile(
    user_id: str,
    db: Session = Depends(get_db),
    current_user: User = RequireCustomerRows,
):
    """Get customer profile with segmentation data."""
    return get_customer_profile(
        db, current_user, user_id,
        include_contact=_may_see_contact_details(db, current_user),
    )


@router.get("/segment/{segment}")
def get_segment_users(
    segment: str,
    db: Session = Depends(get_db),
    current_user: User = RequireCustomerRows,
    limit: int = Query(default=100, ge=1, le=10000),
):
    """Get all members of a customer segment."""
    return get_segment_members(
        db, current_user, segment, limit=limit,
        include_contact=_may_see_contact_details(db, current_user),
    )


@router.get("/segment/{segment}/stats")
def get_segment_stats(
    segment: str,
    db: Session = Depends(get_db),
    current_user: User = RequireAnalyticsView,
):
    """Get statistics for a segment."""
    return get_segment_statistics(db, current_user, segment)


@router.get("/overview")
def get_overview(
    db: Session = Depends(get_db),
    current_user: User = RequireAnalyticsView,
):
    """Get overview statistics for all segments."""
    return get_all_segments_overview(db, current_user)


@router.get("/churn-risk")
def get_churn_risk(
    db: Session = Depends(get_db),
    current_user: User = RequireCustomerRows,
    threshold: float = Query(default=0.7, ge=0, le=1),
    limit: int = Query(default=100, ge=1, le=10000),
):
    """Get users at high risk of churning."""
    return get_churn_risk_users(
        db, current_user, threshold=threshold, limit=limit,
        include_contact=_may_see_contact_details(db, current_user),
    )


@router.get("/segment/{segment}/export")
def export_segment(
    segment: str,
    db: Session = Depends(get_db),
    current_user: User = RequireCustomerExport,
):
    """Export segment data for email campaign."""
    return export_segment_for_campaign(db, current_user, segment)
