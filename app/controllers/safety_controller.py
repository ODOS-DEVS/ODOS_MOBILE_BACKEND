"""Reporting content, blocking people, and what admins do about reports."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.controllers.chat_controller import publish_threads_between, remove_chat_message
from app.controllers.review_controller import _build_user_display_name
from app.core.admin_pagination import paginate_scalars
from app.core.event_types import ADMIN_REPORT_RESOLVED
from app.models import (
    ChatMessage,
    ChatThread,
    ChatThreadType,
    ContentReport,
    Product,
    Review,
    Service,
    ServiceReview,
    Store,
    User,
    UserBlock,
)
from app.schemas.admin import AdminProductStatusUpdate, AdminReviewModerationUpdate
from app.schemas.pagination import AdminPageRead
from app.schemas.safety import (
    AdminReportRead,
    BlockCreate,
    BlockRead,
    ReportCreate,
)
from app.services.admin_rbac import has_any_permission
from app.services.event_log_service import record_admin_event

#: How much of a reported conversation ODOS keeps. Said to the person reporting.
SNAPSHOT_MESSAGES = 20

RESOLVED_AS = {"dismiss": "dismissed", "hide": "hidden", "handled": "handled", "restore": "dismissed"}


def _gone(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"That {what} is no longer there.")


def _uuid(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise _gone(what) from exc


# --- Reporting ---------------------------------------------------------------


def _own_shop_thread(db: Session, user: User, thread_id: uuid.UUID) -> ChatThread:
    """A shop chat this person is in. To anyone else it doesn't exist."""
    thread = db.get(ChatThread, thread_id)
    if thread is None or user.id not in {thread.customer_user_id, thread.vendor_user_id}:
        raise _gone("chat")
    if thread.thread_type != ChatThreadType.STORE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ODOS support chats can't be reported or blocked.",
        )
    return thread


def _message_snapshot(message: ChatMessage, reporter: User) -> dict[str, Any]:
    return {
        "from_reporter": message.sender_user_id == reporter.id,
        "body": message.body,
        "attachment_url": message.attachment_url,
        "attachment_type": message.attachment_type,
        "attachment_name": message.attachment_name,
        "sent_at": message.created_at.isoformat(),
    }


def _describe_target(
    db: Session, user: User, target_type: str, target_id: str
) -> tuple[uuid.UUID | None, str | None, dict[str, Any]]:
    """Who is behind the thing, which shop, and how it reads right now."""
    if target_type == "chat_message":
        message = db.get(ChatMessage, _uuid(target_id, "message"))
        if message is None:
            raise _gone("message")
        thread = _own_shop_thread(db, user, message.thread_id)
        return message.sender_user_id, thread.store_id, {"messages": [_message_snapshot(message, user)]}

    if target_type == "chat_thread":
        thread = _own_shop_thread(db, user, _uuid(target_id, "chat"))
        latest = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.thread_id == thread.id)
            .order_by(ChatMessage.created_at.desc())
            .limit(SNAPSHOT_MESSAGES)
        ).all()
        other = thread.vendor_user_id if user.id == thread.customer_user_id else thread.customer_user_id
        return other, thread.store_id, {
            "messages": [_message_snapshot(message, user) for message in reversed(latest)]
        }

    if target_type == "review":
        review = db.get(Review, _uuid(target_id, "review"))
        if review is None or review.is_hidden:
            raise _gone("review")
        product = db.get(Product, review.product_id)
        return review.user_id, product.store_id if product else None, {
            "title": product.title if product else None,
            "rating": review.rating,
            "body": review.comment,
            "reply": review.vendor_reply,
        }

    if target_type == "service_review":
        service_review = db.get(ServiceReview, _uuid(target_id, "review"))
        if service_review is None or service_review.status != "published":
            raise _gone("review")
        return service_review.customer_user_id, service_review.store_id, {
            "rating": service_review.rating,
            "body": service_review.comment,
            "reply": service_review.provider_response,
        }

    if target_type == "store":
        store = db.get(Store, target_id)
        if store is None or not store.is_active:
            raise _gone("shop")
        return store.vendor_user_id, store.id, {
            "title": store.title,
            "body": store.description,
            "images": [url for url in (store.image_url, store.image_banner_url) if url],
        }

    if target_type == "service":
        service = db.get(Service, target_id)
        if service is None or service.status != "active":
            raise _gone("service")
        return service.vendor_user_id, service.store_id, {
            "title": service.title,
            "body": service.description or service.summary,
            "price": float(service.base_price),
            "images": [image.image_url for image in service.images if image.image_url],
        }

    product = db.get(Product, target_id)
    if product is None or not product.is_active:
        raise _gone("product")
    images = list(dict.fromkeys(url for url in (product.image_url, *(product.image_urls or [])) if url))
    return product.vendor_user_id, product.store_id, {
        "title": product.title,
        "body": product.description,
        "price": float(product.price) if product.price is not None else None,
        "images": images,
    }


def create_report(db: Session, user: User, payload: ReportCreate) -> None:
    reported_user_id, store_id, snapshot = _describe_target(
        db, user, payload.target_type, payload.target_id
    )
    if reported_user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="You can't report something of your own."
        )
    # The index decides, so sending it twice at once still makes one report.
    db.execute(
        pg_insert(ContentReport)
        .values(
            id=uuid.uuid4(),
            reporter_user_id=user.id,
            target_type=payload.target_type,
            target_id=payload.target_id,
            reported_user_id=reported_user_id,
            store_id=store_id,
            reason=payload.reason,
            note=payload.note,
            snapshot=snapshot,
            status="open",
        )
        .on_conflict_do_nothing()
    )
    db.commit()


# --- Blocking ----------------------------------------------------------------


def _block_read(block: UserBlock, person: User, shop: Store | None) -> BlockRead:
    if block.known_as == "shop":
        name = shop.title if shop else "Shop"
    elif block.known_as == "reviewer":
        # A review shows a first name and an initial, and so does this.
        name = _build_user_display_name(person)
    else:
        name = person.full_name
    return BlockRead(id=block.id, known_as=block.known_as, name=name, created_at=block.created_at)


def create_block(db: Session, user: User, payload: BlockCreate) -> BlockRead:
    store_id = None
    if payload.source == "chat_thread":
        thread = _own_shop_thread(db, user, payload.source_id)
        if user.id == thread.customer_user_id:
            blocked_id, known_as, store_id = thread.vendor_user_id, "shop", thread.store_id
        else:
            blocked_id, known_as = thread.customer_user_id, "shopper"
    else:
        model, author = (
            (Review, Review.user_id)
            if payload.source == "review"
            else (ServiceReview, ServiceReview.customer_user_id)
        )
        blocked_id, known_as = db.scalar(select(author).where(model.id == payload.source_id)), "reviewer"
        if blocked_id is None:
            raise _gone("review")
    if blocked_id == user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can't block yourself.")

    statement = pg_insert(UserBlock).values(
        id=uuid.uuid4(),
        blocker_user_id=user.id,
        blocked_user_id=blocked_id,
        known_as=known_as,
        store_id=store_id,
    )
    # Meeting the same person again in chat gives the block its fuller name;
    # meeting them again on a review changes nothing.
    statement = (
        statement.on_conflict_do_nothing(constraint="uq_user_blocks_pair")
        if known_as == "reviewer"
        else statement.on_conflict_do_update(
            constraint="uq_user_blocks_pair", set_={"known_as": known_as, "store_id": store_id}
        )
    )
    db.execute(statement)
    db.commit()
    block = db.scalar(
        select(UserBlock)
        .where(UserBlock.blocker_user_id == user.id, UserBlock.blocked_user_id == blocked_id)
        .execution_options(populate_existing=True)
    )
    if block is None:  # unblocked from another device in the same instant
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Please try that again.")
    publish_threads_between(db, user.id, blocked_id)
    return _block_read(
        block, db.get(User, blocked_id), db.get(Store, block.store_id) if block.store_id else None
    )


def list_blocks(db: Session, user: User) -> list[BlockRead]:
    rows = db.execute(
        select(UserBlock, User, Store)
        .join(User, User.id == UserBlock.blocked_user_id)
        .outerjoin(Store, Store.id == UserBlock.store_id)
        .where(UserBlock.blocker_user_id == user.id)
        .order_by(UserBlock.created_at.desc(), UserBlock.id)
    ).all()
    return [_block_read(block, person, shop) for block, person, shop in rows]


def remove_block(db: Session, user: User, block_id: uuid.UUID) -> None:
    block = db.scalar(
        select(UserBlock).where(UserBlock.id == block_id, UserBlock.blocker_user_id == user.id)
    )
    if block is None:
        return
    blocked_id = block.blocked_user_id
    db.delete(block)
    db.commit()
    publish_threads_between(db, user.id, blocked_id)


# --- Admin desk --------------------------------------------------------------


def _admin_reads(db: Session, reports: list[ContentReport]) -> list[AdminReportRead]:
    user_ids = {
        person
        for report in reports
        for person in (report.reporter_user_id, report.reported_user_id, report.resolved_by_user_id)
        if person
    }
    names = dict(db.execute(select(User.id, User.full_name).where(User.id.in_(user_ids))).tuples().all())
    shops = dict(
        db.execute(
            select(Store.id, Store.title).where(Store.id.in_({r.store_id for r in reports if r.store_id}))
        ).tuples().all()
    )
    open_counts = {
        (target_type, target_id): count
        for target_type, target_id, count in db.execute(
            select(ContentReport.target_type, ContentReport.target_id, func.count())
            .where(
                ContentReport.status == "open",
                ContentReport.target_id.in_({report.target_id for report in reports}),
            )
            .group_by(ContentReport.target_type, ContentReport.target_id)
        ).all()
    }
    return [
        AdminReportRead(
            id=report.id,
            target_type=report.target_type,
            target_id=report.target_id,
            reason=report.reason,
            note=report.note,
            snapshot=report.snapshot,
            status=report.status,
            reporter_user_id=report.reporter_user_id,
            reporter_name=names.get(report.reporter_user_id, "Deleted user"),
            reported_user_id=report.reported_user_id,
            reported_user_name=names.get(report.reported_user_id),
            store_id=report.store_id,
            store_name=shops.get(report.store_id),
            open_reports=open_counts.get((report.target_type, report.target_id), 0),
            resolved_by_name=names.get(report.resolved_by_user_id),
            resolved_at=report.resolved_at,
            created_at=report.created_at,
        )
        for report in reports
    ]


def list_admin_reports(
    db: Session, *, view: str, limit: int, offset: int
) -> AdminPageRead[AdminReportRead]:
    is_open = ContentReport.status == "open"
    statement = (
        select(ContentReport)
        .where(is_open if view == "open" else ~is_open)
        .order_by(
            (ContentReport.created_at if view == "open" else ContentReport.resolved_at).desc(),
            ContentReport.id,
        )
    )
    reports, has_more = paginate_scalars(db, statement, limit=limit, offset=offset)
    return AdminPageRead(items=_admin_reads(db, reports), has_more=has_more)


def count_open_reports(db: Session) -> int:
    return db.scalar(select(func.count(ContentReport.id)).where(ContentReport.status == "open")) or 0


def _set_hidden(db: Session, admin: User, report: ContentReport, hidden: bool) -> None:
    """Take the content off the site, or put a review back. Content its author
    already deleted needs nothing more."""
    from app.controllers.admin.commerce import moderate_admin_review
    from app.controllers.admin.products import update_admin_product_status
    from app.controllers.admin.services import set_service_admin_status
    from app.controllers.service_controller import recompute_service_review_metrics

    if report.target_type == "review":
        if db.get(Review, uuid.UUID(report.target_id)):
            moderate_admin_review(
                db,
                admin,
                report.target_id,
                AdminReviewModerationUpdate(is_hidden=hidden, moderation_reason=f"Reported: {report.reason}"),
            )
    elif report.target_type == "service_review":
        review = db.get(ServiceReview, uuid.UUID(report.target_id))
        if review:
            review.status = "hidden" if hidden else "published"
            db.flush()
            recompute_service_review_metrics(db, review.service_id)
    elif not hidden:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Only a review can be shown again from here."
        )
    elif report.target_type == "chat_message":
        message = db.get(ChatMessage, uuid.UUID(report.target_id))
        if message:
            remove_chat_message(db, message)
    elif report.target_type == "product":
        if not has_any_permission(db, admin, ["products.unpublish", "products.reject"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Hiding a product needs the Unpublish products permission.",
            )
        if db.get(Product, report.target_id):
            update_admin_product_status(
                db, admin, report.target_id, AdminProductStatusUpdate(status="hidden")
            )
    elif report.target_type == "service":
        if not has_any_permission(db, admin, ["services.moderate"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Hiding a service needs the Moderate services permission.",
            )
        if db.get(Service, report.target_id):
            # Sent back, not paused: a paused service can be switched on again by its provider.
            set_service_admin_status(
                db,
                report.target_id,
                "rejected",
                reason="ODOS took this service down after a report. Correct it, then send it for review again.",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This can't be hidden from here. Suspend the shop or the account instead.",
        )


def resolve_report(db: Session, admin: User, report_id: uuid.UUID, action: str) -> AdminReportRead:
    report = db.scalar(select(ContentReport).where(ContentReport.id == report_id).with_for_update())
    if report is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found.")
    before = report.status
    expected = "hidden" if action == "restore" else "open"
    if before != expected:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Somebody already dealt with this report."
        )

    if action in {"hide", "restore"}:
        _set_hidden(db, admin, report, action == "hide")
        # The content is gone (or back) for everyone who reported it.
        matching = [
            ContentReport.target_type == report.target_type,
            ContentReport.target_id == report.target_id,
            ContentReport.status == expected,
        ]
    else:
        matching = [ContentReport.id == report.id, ContentReport.status == expected]
    db.execute(
        update(ContentReport)
        .where(*matching)
        .values(
            status=RESOLVED_AS[action], resolved_by_user_id=admin.id, resolved_at=datetime.now(UTC)
        )
    )
    record_admin_event(
        db,
        admin_user=admin,
        event_type=ADMIN_REPORT_RESOLVED,
        action=f"report.{action}",
        entity_type="content_report",
        entity_id=str(report_id),
        before_state={"status": before},
        after_state={"status": RESOLVED_AS[action]},
        metadata={"target_type": report.target_type, "target_id": report.target_id},
        commit=False,
    )
    db.commit()
    db.refresh(report)
    return _admin_reads(db, [report])[0]
