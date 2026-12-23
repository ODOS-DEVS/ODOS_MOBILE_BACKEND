"""Public side of the Resources hub: browse, search, read, react.

Visibility in one sentence: a resource is public when it is `published` and
its `published_at` has passed; audience never hides anything except a
members-only resource, which needs a signed-in viewer whose audience overlaps
the resource's (administrators always pass). Every public read goes through
`public_clauses` + `access_clause`, so a draft, archived or scheduled resource
cannot leak through one endpoint that forgot a filter.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import Select, case, cast, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.orm import Session
from sqlalchemy.types import String

from app.core.config import settings
from app.models import GuideVideo, Resource, ResourceCategory, User, UserRole
from app.models.catalog import Store
from app.models.resource import (
    ResourceBookmark,
    ResourceFeedback,
    ResourcePlayEvent,
    ResourceSearchMiss,
    ResourceSection,
    ResourceSuggestion,
    ResourceView,
)
from app.schemas.resource import (
    CategoryRef,
    CategoryWithCount,
    FeedbackCounts,
    HomeSection,
    KindCount,
    ResourceCta,
    ResourceDetail,
    ResourceHomeResponse,
    ResourceListResponse,
    ResourceRead,
    ResourceStats,
    ResourceVideo,
    ResourceViewerState,
    SuggestionCreate,
)

DEFAULT_SECTION_LIMIT = 8
RELATED_LIMIT = 6
HISTORY_LIMIT = 20
POPULAR_WINDOW_DAYS = 30
SEARCH_TERM_MAX = 80

NOT_FOUND_DETAIL = "We couldn't find that resource."
MEMBERS_ONLY_DETAIL = (
    "This resource is for Odos members. Sign in with an account it's meant for to read it."
)
MEMBERS_ONLY_CODE = "RESOURCE_MEMBERS_ONLY"


def utcnow() -> datetime:
    return datetime.now(UTC)


def text_array(values: Iterable[str]):
    """A varchar[] literal, so `&&` and `@>` compare like with like."""
    return cast(literal(list(values), ARRAY(String(40))), ARRAY(String(40)))


# --------------------------------------------------------------------------
# Who is looking
# --------------------------------------------------------------------------


def is_admin(user: User | None) -> bool:
    return bool(user is not None and user.role == UserRole.ADMIN)


def viewer_audiences(db: Session, user: User | None) -> list[str]:
    """The audiences a viewer belongs to, from what their store actually does.

    Shoppers always; then product and/or service vendor from the offerings of
    any store they own that has not been deleted (`Store.offerings`, NULL
    meaning products only — the column's own default). Signed out: none.
    """
    if user is None:
        return []
    audiences = ["shoppers"]
    offerings_rows = db.scalars(
        select(Store.offerings).where(Store.vendor_user_id == user.id, Store.deleted_at.is_(None))
    ).all()
    sells_products = offers_services = False
    for offerings in offerings_rows:
        values = offerings if offerings else ["products"]
        sells_products = sells_products or "products" in values
        offers_services = offers_services or "services" in values
    if sells_products:
        audiences.append("product_vendors")
    if offers_services:
        audiences.append("service_providers")
    if sells_products and offers_services:
        audiences.append("hybrid_vendors")
    return audiences


def primary_audience(audiences: list[str]) -> str:
    """The most specific audience, for aggregate reporting only."""
    for candidate in ("hybrid_vendors", "service_providers", "product_vendors", "shoppers"):
        if candidate in audiences:
            return candidate
    return "guests"


def _hash(raw: str) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def viewer_key(user: User | None, visitor_id: str | None) -> str | None:
    """A keyed hash naming the viewer for de-duplication, never reversible to
    an account or a browser id without the server secret."""
    if user is not None:
        return _hash(f"u:{user.id}")
    if visitor_id:
        return _hash(f"v:{visitor_id}")
    return None


# --------------------------------------------------------------------------
# Visibility
# --------------------------------------------------------------------------


def public_clauses(now: datetime | None = None) -> list:
    now = now or utcnow()
    return [
        Resource.status == "published",
        Resource.published_at.is_not(None),
        Resource.published_at <= now,
    ]


def access_clause(user: User | None, audiences: list[str]):
    if is_admin(user):
        return true()
    if user is None:
        return Resource.is_members_only.is_(False)
    return or_(
        Resource.is_members_only.is_(False),
        Resource.audiences.overlap(text_array(["everyone", *audiences])),
    )


def is_public(resource: Resource, now: datetime | None = None) -> bool:
    now = now or utcnow()
    return (
        resource.status == "published"
        and resource.published_at is not None
        and resource.published_at <= now
    )


def can_access(resource: Resource, user: User | None, audiences: list[str]) -> bool:
    if not resource.is_members_only or is_admin(user):
        return True
    if user is None:
        return False
    return bool(set(resource.audiences or []) & {"everyone", *audiences})


def visible_select(user: User | None, audiences: list[str]) -> Select:
    return select(Resource).where(*public_clauses(), access_clause(user, audiences))


def get_public_resource(
    db: Session, slug: str, user: User | None, audiences: list[str]
) -> Resource:
    resource = db.scalar(select(Resource).where(Resource.slug == slug.strip().lower()))
    if resource is None or not is_public(resource):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_DETAIL)
    if not can_access(resource, user, audiences):
        raise HTTPException(
            # Signed out: 401, so the site can offer sign-in. Signed in but
            # the wrong audience: 403, because signing in again won't help.
            status_code=status.HTTP_401_UNAUTHORIZED if user is None else status.HTTP_403_FORBIDDEN,
            detail=MEMBERS_ONLY_DETAIL,
            headers={"X-Error-Code": MEMBERS_ONLY_CODE},
        )
    return resource


# --------------------------------------------------------------------------
# Serialisation
# --------------------------------------------------------------------------


def stats_for(db: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, ResourceStats]:
    if not ids:
        return {}
    views = dict(
        db.execute(
            select(ResourceView.resource_id, func.count())
            .where(ResourceView.resource_id.in_(ids))
            .group_by(ResourceView.resource_id)
        ).all()
    )
    votes = db.execute(
        select(
            ResourceFeedback.resource_id,
            func.count().filter(ResourceFeedback.helpful.is_(True)),
            func.count().filter(ResourceFeedback.helpful.is_(False)),
        )
        .where(ResourceFeedback.resource_id.in_(ids))
        .group_by(ResourceFeedback.resource_id)
    ).all()
    helpful = {row[0]: (int(row[1]), int(row[2])) for row in votes}
    return {
        resource_id: ResourceStats(
            views=int(views.get(resource_id, 0)),
            helpful=helpful.get(resource_id, (0, 0))[0],
            not_helpful=helpful.get(resource_id, (0, 0))[1],
        )
        for resource_id in ids
    }


def video_for(resource: Resource, guide: GuideVideo | None) -> ResourceVideo | None:
    if guide is not None:
        return ResourceVideo(
            provider=guide.provider or "cloudinary",
            embed_url=None,
            video_url=guide.video_url,
            thumbnail_url=resource.video_thumbnail_url or guide.thumbnail_url,
            width=guide.width,
            height=guide.height,
            duration_seconds=guide.duration_seconds,
        )
    if resource.video_url:
        return ResourceVideo(
            provider=resource.video_provider or "file",
            embed_url=resource.video_embed_url,
            video_url=resource.video_url,
            thumbnail_url=resource.video_thumbnail_url,
            width=resource.video_width,
            height=resource.video_height,
            duration_seconds=resource.duration_seconds,
        )
    return None


def lookup_maps(db: Session, resources: list[Resource]):
    category_ids = {r.category_id for r in resources if r.category_id}
    guide_ids = {r.guide_video_id for r in resources if r.guide_video_id}
    categories = (
        {
            c.id: c
            for c in db.scalars(select(ResourceCategory).where(ResourceCategory.id.in_(category_ids)))
        }
        if category_ids
        else {}
    )
    guides = (
        {g.id: g for g in db.scalars(select(GuideVideo).where(GuideVideo.id.in_(guide_ids)))}
        if guide_ids
        else {}
    )
    return categories, guides


def resource_fields(
    resource: Resource,
    category: ResourceCategory | None,
    guide: GuideVideo | None,
    stats: ResourceStats | None,
) -> dict:
    video = video_for(resource, guide)
    duration = resource.duration_seconds
    if duration is None and video is not None:
        duration = video.duration_seconds
    cta = None
    if resource.cta_label and resource.cta_href:
        cta = ResourceCta(
            label=resource.cta_label, href=resource.cta_href, requires=resource.cta_requires
        )
    return {
        "id": resource.id,
        "slug": resource.slug,
        "kind": resource.kind,
        "title": resource.title,
        "summary": resource.summary or "",
        "cover_image_url": resource.cover_image_url or (video.thumbnail_url if video else None),
        "category": (
            CategoryRef(id=category.id, slug=category.slug, title=category.title)
            if category
            else None
        ),
        "tags": list(resource.tags or []),
        "audiences": list(resource.audiences or []),
        "is_featured": resource.is_featured,
        "is_members_only": resource.is_members_only,
        "published_at": resource.published_at,
        "updated_at": resource.updated_at,
        "reading_minutes": resource.reading_minutes,
        "duration_seconds": duration,
        "video": video,
        "feature_key": resource.feature_key,
        "cta": cta,
        "stats": stats or ResourceStats(),
    }


def serialize_many(db: Session, resources: list[Resource]) -> list[ResourceRead]:
    categories, guides = lookup_maps(db, resources)
    stats = stats_for(db, [r.id for r in resources])
    return [
        ResourceRead(
            **resource_fields(
                r,
                categories.get(r.category_id) if r.category_id else None,
                guides.get(r.guide_video_id) if r.guide_video_id else None,
                stats.get(r.id),
            )
        )
        for r in resources
    ]


# --------------------------------------------------------------------------
# Listing and search
# --------------------------------------------------------------------------


def popular_views_subquery(days: int = POPULAR_WINDOW_DAYS):
    since = (utcnow() - timedelta(days=days)).date()
    return (
        select(ResourceView.resource_id.label("resource_id"), func.count().label("views"))
        .where(ResourceView.view_date >= since)
        .group_by(ResourceView.resource_id)
        .subquery()
    )


def escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_parts(q: str):
    tsquery = func.websearch_to_tsquery("english", q)
    pattern = f"%{escape_like(q)}%"
    title_hit = Resource.title.ilike(pattern, escape="\\")
    match = or_(
        Resource.search_vector.op("@@")(tsquery),
        title_hit,
        Resource.summary.ilike(pattern, escape="\\"),
        Resource.search_keywords.ilike(pattern, escape="\\"),
        Resource.body_text.ilike(pattern, escape="\\"),
    )
    rank = func.ts_rank(Resource.search_vector, tsquery) + case((title_hit, 1.0), else_=0.0)
    return match, rank


def _apply_filters(
    statement: Select, *, kind=None, category=None, audience=None, tag=None
) -> Select:
    if kind:
        statement = statement.where(Resource.kind == kind)
    if category:
        statement = statement.join(
            ResourceCategory, ResourceCategory.id == Resource.category_id
        ).where(ResourceCategory.slug == category.strip().lower())
    if audience:
        statement = statement.where(Resource.audiences.overlap(text_array(audience_match(audience))))
    if tag:
        statement = statement.where(Resource.tags.contains(text_array([tag.strip().lower()])))
    return statement


def audience_match(audience: str, *, include_everyone: bool = False) -> list[str]:
    """Audiences that satisfy a filter. A hybrid vendor is both a product
    vendor and a service provider, so hybrid material answers either."""
    matches = [audience]
    if audience in {"product_vendors", "service_providers"}:
        matches.append("hybrid_vendors")
    if include_everyone and audience != "everyone":
        matches.append("everyone")
    return matches


def _recommended_order(audiences: list[str]):
    preferred = list(audiences) or ["shoppers"]
    return [
        Resource.is_featured.desc(),
        case((Resource.audiences.overlap(text_array(preferred)), 0), else_=1),
        Resource.sort_order.asc(),
        Resource.published_at.desc(),
    ]


def normalise_search_term(q: str) -> str:
    return " ".join(q.lower().split())[:SEARCH_TERM_MAX].strip()


def record_search_miss(db: Session, q: str) -> None:
    term = normalise_search_term(q)
    if not term:
        return
    statement = insert(ResourceSearchMiss).values(
        id=uuid.uuid4(), term=term, day=utcnow().date(), count=1
    )
    statement = statement.on_conflict_do_update(
        constraint="uq_resource_search_misses_term_day",
        set_={"count": ResourceSearchMiss.count + 1},
    )
    db.execute(statement)
    db.commit()


def list_resources(
    db: Session,
    user: User | None,
    *,
    q: str | None = None,
    kind: str | None = None,
    category: str | None = None,
    audience: str | None = None,
    tag: str | None = None,
    sort: str | None = None,
    limit: int = 24,
    offset: int = 0,
) -> ResourceListResponse:
    audiences = viewer_audiences(db, user)
    q = (q or "").strip()[:200] or None
    statement = _apply_filters(
        visible_select(user, audiences), kind=kind, category=category, audience=audience, tag=tag
    )
    rank = None
    if q:
        match, rank = _search_parts(q)
        statement = statement.where(match)

    total = db.scalar(select(func.count()).select_from(statement.order_by(None).subquery())) or 0

    sort = sort or ("relevance" if q else "recommended")
    if sort == "relevance" and rank is not None:
        statement = statement.order_by(rank.desc(), Resource.published_at.desc())
    elif sort == "newest":
        statement = statement.order_by(Resource.published_at.desc())
    elif sort == "popular":
        popular = popular_views_subquery()
        statement = statement.outerjoin(popular, popular.c.resource_id == Resource.id).order_by(
            func.coalesce(popular.c.views, 0).desc(), Resource.published_at.desc()
        )
    else:
        statement = statement.order_by(*_recommended_order(audiences))
    statement = statement.order_by(Resource.id)

    resources = list(db.scalars(statement.limit(limit).offset(offset)).all())

    if q and total == 0 and offset == 0:
        # Only the first page: paging through nothing is not a second search.
        record_search_miss(db, q)

    return ResourceListResponse(
        items=serialize_many(db, resources), total=int(total), limit=limit, offset=offset
    )


# --------------------------------------------------------------------------
# Home
# --------------------------------------------------------------------------


def _ordered_pick(db: Session, base: Select, ids: list) -> list[Resource]:
    wanted = []
    for raw in ids or []:
        try:
            wanted.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not wanted:
        return []
    found = {r.id: r for r in db.scalars(base.where(Resource.id.in_(wanted))).all()}
    return [found[i] for i in wanted if i in found]


def _config_uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def _resolve_section(
    db: Session,
    section: ResourceSection,
    user: User | None,
    audiences: list[str],
    audience_filter: str | None = None,
) -> list[Resource]:
    config = section.config or {}
    limit = int(config.get("limit") or DEFAULT_SECTION_LIMIT)
    base = visible_select(user, audiences)
    if audience_filter:
        base = base.where(
            Resource.audiences.overlap(
                text_array(audience_match(audience_filter, include_everyone=True))
            )
        )
    filtered = _apply_filters(base, kind=config.get("kind"), audience=config.get("audience"))
    category_id = _config_uuid(config.get("category_id"))
    if category_id:
        filtered = filtered.where(Resource.category_id == category_id)

    if section.kind == "collection":
        return _ordered_pick(db, base, config.get("resource_ids") or [])[:limit]
    if section.kind == "featured":
        if config.get("resource_ids"):
            return _ordered_pick(db, base, config["resource_ids"])[:limit]
        statement = filtered.where(Resource.is_featured.is_(True)).order_by(
            Resource.sort_order, Resource.published_at.desc()
        )
    elif section.kind == "latest":
        statement = filtered.order_by(Resource.published_at.desc())
    elif section.kind == "popular":
        popular = popular_views_subquery()
        statement = filtered.join(popular, popular.c.resource_id == Resource.id).order_by(
            popular.c.views.desc(), Resource.published_at.desc()
        )
    elif section.kind == "for_you":
        preferred = audiences or ["shoppers"]
        specific = [a for a in preferred if a != "shoppers"] or ["shoppers"]
        statement = filtered.where(Resource.audiences.overlap(text_array(preferred))).order_by(
            # The most specific match first: a hybrid vendor sees vendor
            # material before generic shopper tips.
            case((Resource.audiences.overlap(text_array(specific)), 0), else_=1),
            Resource.is_featured.desc(),
            Resource.published_at.desc(),
        )
    elif section.kind == "category":
        if not category_id:
            return []
        statement = filtered.order_by(
            Resource.is_featured.desc(), Resource.sort_order, Resource.published_at.desc()
        )
    elif section.kind == "kind":
        if not config.get("kind"):
            return []
        statement = filtered.order_by(Resource.is_featured.desc(), Resource.published_at.desc())
    else:
        return []
    return list(db.scalars(statement.order_by(Resource.id).limit(limit)).all())


def _category_counts(
    db: Session, user: User | None, audiences: list[str]
) -> list[CategoryWithCount]:
    counts = dict(
        db.execute(
            select(Resource.category_id, func.count())
            .where(
                *public_clauses(),
                access_clause(user, audiences),
                Resource.category_id.is_not(None),
            )
            .group_by(Resource.category_id)
        ).all()
    )
    categories = db.scalars(
        select(ResourceCategory)
        .where(ResourceCategory.is_active.is_(True))
        .order_by(ResourceCategory.sort_order, ResourceCategory.title)
    ).all()
    return [
        CategoryWithCount.model_validate(category).model_copy(
            update={"count": int(counts.get(category.id, 0))}
        )
        for category in categories
    ]


def list_categories(db: Session, user: User | None) -> list[CategoryWithCount]:
    return _category_counts(db, user, viewer_audiences(db, user))


def get_home(
    db: Session, user: User | None, audience_filter: str | None = None
) -> ResourceHomeResponse:
    audiences = viewer_audiences(db, user)
    sections = db.scalars(
        select(ResourceSection)
        .where(ResourceSection.is_enabled.is_(True))
        .order_by(ResourceSection.sort_order, ResourceSection.created_at)
    ).all()

    resolved: list[tuple[ResourceSection, list[Resource]]] = []
    for section in sections:
        resources = _resolve_section(db, section, user, audiences, audience_filter)
        if resources:
            resolved.append((section, resources))

    everything = {r.id: r for _, resources in resolved for r in resources}
    serialized = {item.id: item for item in serialize_many(db, list(everything.values()))}

    kinds = db.execute(
        select(Resource.kind, func.count())
        .where(*public_clauses(), access_clause(user, audiences))
        .group_by(Resource.kind)
        .order_by(func.count().desc(), Resource.kind)
    ).all()

    return ResourceHomeResponse(
        sections=[
            HomeSection(
                id=section.id,
                title=section.title,
                subtitle=section.subtitle,
                kind=section.kind,
                resources=[serialized[r.id] for r in resources],
            )
            for section, resources in resolved
        ],
        categories=_category_counts(db, user, audiences),
        kinds=[KindCount(kind=kind, count=int(count)) for kind, count in kinds],
        audience=audiences,
    )


# --------------------------------------------------------------------------
# Detail
# --------------------------------------------------------------------------


def related_for(
    db: Session, resource: Resource, user: User | None, audiences: list[str]
) -> list[Resource]:
    base = visible_select(user, audiences).where(Resource.id != resource.id)
    picked = _ordered_pick(db, base, list(resource.related_ids or []))[:RELATED_LIMIT]
    remaining = RELATED_LIMIT - len(picked)
    if remaining <= 0:
        return picked

    score = (
        case((Resource.category_id == resource.category_id, 3), else_=0)
        if resource.category_id
        else literal(0)
    )
    if resource.tags:
        score = score + case((Resource.tags.overlap(text_array(resource.tags)), 2), else_=0)
    score = score + case((Resource.kind == resource.kind, 1), else_=0)

    statement = base.where(score > 0)
    if picked:
        statement = statement.where(Resource.id.not_in([r.id for r in picked]))
    filler = db.scalars(
        statement.order_by(score.desc(), Resource.published_at.desc(), Resource.id).limit(remaining)
    ).all()
    return picked + list(filler)


def build_detail(
    db: Session,
    resource: Resource,
    user: User | None,
    audiences: list[str],
    *,
    visitor_id: str | None = None,
) -> dict:
    categories, guides = lookup_maps(db, [resource])
    stats = stats_for(db, [resource.id]).get(resource.id)
    fields = resource_fields(
        resource,
        categories.get(resource.category_id) if resource.category_id else None,
        guides.get(resource.guide_video_id) if resource.guide_video_id else None,
        stats,
    )

    viewer = ResourceViewerState()
    if user is not None:
        viewer.bookmarked = (
            db.scalar(
                select(ResourceBookmark.id).where(
                    ResourceBookmark.user_id == user.id,
                    ResourceBookmark.resource_id == resource.id,
                )
            )
            is not None
        )
    key = viewer_key(user, visitor_id)
    if key is not None:
        vote = db.scalar(
            select(ResourceFeedback.helpful).where(
                ResourceFeedback.resource_id == resource.id, ResourceFeedback.voter_key == key
            )
        )
        if vote is not None:
            viewer.feedback = "helpful" if vote else "not_helpful"

    return {
        **fields,
        "body": list(resource.body or []),
        "related": serialize_many(db, related_for(db, resource, user, audiences)),
        "viewer": viewer,
    }


def get_resource_detail(
    db: Session, slug: str, user: User | None, visitor_id: str | None = None
) -> ResourceDetail:
    audiences = viewer_audiences(db, user)
    resource = get_public_resource(db, slug, user, audiences)
    return ResourceDetail(**build_detail(db, resource, user, audiences, visitor_id=visitor_id))


# --------------------------------------------------------------------------
# Engagement
# --------------------------------------------------------------------------


def record_view(db: Session, slug: str, user: User | None, visitor_id: str | None) -> None:
    audiences = viewer_audiences(db, user)
    resource = get_public_resource(db, slug, user, audiences)
    key = viewer_key(user, visitor_id)
    if key is None:
        # Nothing to de-duplicate on: counting it would let one refresh-happy
        # client inflate the number every shopper sees.
        return
    now = utcnow()
    statement = insert(ResourceView).values(
        id=uuid.uuid4(),
        resource_id=resource.id,
        user_id=user.id if user is not None else None,
        viewer_key=key,
        viewer_audience=primary_audience(audiences),
        view_date=now.date(),
        created_at=now,
        last_viewed_at=now,
    )
    statement = statement.on_conflict_do_update(
        constraint="uq_resource_views_daily", set_={"last_viewed_at": now}
    )
    db.execute(statement)
    db.commit()


def record_play(
    db: Session, slug: str, user: User | None, visitor_id: str | None, event: str
) -> None:
    audiences = viewer_audiences(db, user)
    resource = get_public_resource(db, slug, user, audiences)
    key = viewer_key(user, visitor_id)
    if key is None:
        return
    statement = insert(ResourcePlayEvent).values(
        id=uuid.uuid4(),
        resource_id=resource.id,
        viewer_key=key,
        event=event,
        event_date=utcnow().date(),
    )
    db.execute(statement.on_conflict_do_nothing(constraint="uq_resource_play_events_daily"))
    db.commit()


def record_feedback(
    db: Session, slug: str, user: User | None, visitor_id: str | None, helpful: bool
) -> FeedbackCounts:
    audiences = viewer_audiences(db, user)
    resource = get_public_resource(db, slug, user, audiences)
    key = viewer_key(user, visitor_id)
    if key is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Sign in, or send a visitor_id, so your vote is counted once.",
        )
    now = utcnow()
    statement = insert(ResourceFeedback).values(
        id=uuid.uuid4(),
        resource_id=resource.id,
        voter_key=key,
        helpful=helpful,
        created_at=now,
        updated_at=now,
    )
    statement = statement.on_conflict_do_update(
        constraint="uq_resource_feedback_voter", set_={"helpful": helpful, "updated_at": now}
    )
    db.execute(statement)
    db.commit()
    stats = stats_for(db, [resource.id])[resource.id]
    return FeedbackCounts(helpful=stats.helpful, not_helpful=stats.not_helpful)


def add_bookmark(db: Session, slug: str, user: User) -> None:
    resource = get_public_resource(db, slug, user, viewer_audiences(db, user))
    statement = insert(ResourceBookmark).values(
        id=uuid.uuid4(), user_id=user.id, resource_id=resource.id
    )
    db.execute(statement.on_conflict_do_nothing(constraint="uq_resource_bookmarks_user_resource"))
    db.commit()


def remove_bookmark(db: Session, slug: str, user: User) -> None:
    # Deliberately does not require the resource to still be public: a reader
    # must be able to clear a bookmark to something since unpublished.
    resource = db.scalar(select(Resource).where(Resource.slug == slug.strip().lower()))
    if resource is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_DETAIL)
    bookmark = db.scalar(
        select(ResourceBookmark).where(
            ResourceBookmark.user_id == user.id, ResourceBookmark.resource_id == resource.id
        )
    )
    if bookmark is not None:
        db.delete(bookmark)
        db.commit()


def list_bookmarks(db: Session, user: User) -> list[ResourceRead]:
    audiences = viewer_audiences(db, user)
    resources = db.scalars(
        visible_select(user, audiences)
        .join(ResourceBookmark, ResourceBookmark.resource_id == Resource.id)
        .where(ResourceBookmark.user_id == user.id)
        .order_by(ResourceBookmark.created_at.desc())
    ).all()
    return serialize_many(db, list(resources))


def list_history(db: Session, user: User) -> list[ResourceRead]:
    audiences = viewer_audiences(db, user)
    latest = (
        select(ResourceView.resource_id, func.max(ResourceView.last_viewed_at).label("seen"))
        .where(ResourceView.user_id == user.id)
        .group_by(ResourceView.resource_id)
        .subquery()
    )
    resources = db.scalars(
        visible_select(user, audiences)
        .join(latest, latest.c.resource_id == Resource.id)
        .order_by(latest.c.seen.desc())
        .limit(HISTORY_LIMIT)
    ).all()
    return serialize_many(db, list(resources))


def create_suggestion(
    db: Session, payload: SuggestionCreate, user: User | None
) -> ResourceSuggestion:
    suggestion = ResourceSuggestion(
        topic=payload.topic,
        details=payload.details,
        audience=payload.audience,
        user_id=user.id if user is not None else None,
        status="new",
    )
    db.add(suggestion)
    db.commit()
    db.refresh(suggestion)
    return suggestion
