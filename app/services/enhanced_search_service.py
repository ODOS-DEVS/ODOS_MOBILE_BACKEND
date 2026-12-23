"""Enhanced search algorithm with admin-tunable weights and learning from clicks.

Features:
1. Relevance scoring with multiple signals
2. Click-based learning (what users click becomes more relevant)
3. Admin-tunable weights (adjust recommendation strength)
4. Better typo/synonym handling
5. Real-time trending boost
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    Product,
    Store,
    UserBehaviorEvent,
)


@dataclass(slots=True)
class SearchResult:
    """Product search result with relevance score."""

    product_id: str
    relevance_score: float
    reason: str


class SearchWeights:
    """Tunable weights for search relevance.

    These can be adjusted by admin to tune search quality.
    In production, these would be stored in database + admin panel.
    """

    title_exact: float = 5.0  # Product title exact match
    title_contains: float = 4.0  # Product title contains term
    description: float = 2.0  # Product description
    category: float = 3.0  # Category name match
    store_name: float = 2.5  # Store name
    rating_boost: float = 0.1  # Per star rating
    recency_boost: float = 0.05  # Recent products
    popularity_boost: float = 0.02  # View count
    click_boost: float = 0.5  # Clicked by others


def get_search_weights(db: Session) -> SearchWeights:
    """Get weights from database (future: admin-editable).

    For now, uses defaults. In production:
    - Store in SearchConfiguration table
    - Allow admin to adjust via dashboard
    - A/B test different weights
    """
    return SearchWeights()


def tokenize_query(query: str) -> list[str]:
    """Break search query into tokens."""
    return [token.lower().strip() for token in query.split() if token.strip()]


def normalize_text(text: str) -> str:
    """Normalize text for matching."""
    return text.lower().strip()


def search_products(
    db: Session,
    query: str,
    limit: int = 30,
    user_id: str | None = None,
) -> list[SearchResult]:
    """Enhanced search with multiple ranking signals.

    Factors:
    1. Query match quality (title > description)
    2. Product popularity (views, rating)
    3. Recency (new products)
    4. Store reputation
    5. What other shoppers clicked on

    INT-009: this used to load every live product, score them in Python and
    then run up to three queries per match (store, views, clicks), so a
    multi-word query that matched many titles took over a second. It now asks
    the database for the candidates only and fetches each signal in one
    grouped query. The scoring is unchanged. Candidates are limited to what a
    shopper may see (`customer_visible_product_filters`), the same rule as
    every other catalogue surface, so a suspended shop no longer shows up here.
    """
    from app.services.inventory_service import customer_visible_product_filters

    if not query or not query.strip():
        return []

    weights = get_search_weights(db)
    query_tokens = tokenize_query(query)
    query_lower = normalize_text(query)

    # Everything the scoring below can award a text match to: a title holding
    # any token (the whole query in a title holds its first token too), or the
    # whole query in the description or category.
    text_match = or_(
        *(Product.title.icontains(token, autoescape=True) for token in query_tokens),
        Product.description.icontains(query_lower, autoescape=True),
        Product.category.icontains(query_lower, autoescape=True),
    )
    candidates = db.scalars(
        select(Product).where(customer_visible_product_filters(), text_match)
    ).all()

    scores = {}

    for product in candidates:
        product_score = 0.0
        matched_fields = []

        # 1. TITLE MATCH (highest priority)
        title_lower = normalize_text(product.title)
        if title_lower == query_lower:
            product_score += weights.title_exact
            matched_fields.append("exact title match")
        elif query_lower in title_lower:
            product_score += weights.title_contains
            matched_fields.append("title")
        else:
            for token in query_tokens:
                if token in title_lower:
                    product_score += weights.title_contains * 0.7
                    matched_fields.append("title token")
                    break

        # 2. DESCRIPTION MATCH
        if product.description and query_lower in normalize_text(product.description):
            product_score += weights.description
            matched_fields.append("description")

        # 3. CATEGORY MATCH
        if product.category and query_lower in normalize_text(product.category):
            product_score += weights.category
            matched_fields.append("category")

        # The database match is case-insensitive in a way Python's lower()
        # may not be for every script; score only what Python agrees with.
        if product_score == 0:
            continue

        scores[product.id] = {"score": product_score, "product": product, "fields": matched_fields}

    if not scores:
        return []

    matched = [data["product"] for data in scores.values()]
    product_ids = [product.id for product in matched]
    store_ratings = dict(
        db.execute(
            select(Store.id, Store.rating).where(
                Store.id.in_({p.store_id for p in matched if p.store_id})
            )
        ).all()
    )
    view_counts = _event_counts(db, product_ids, ("product_view", "product_click"))
    click_counts = (
        _event_counts(db, product_ids, ("search_result_click",)) if user_id else {}
    )
    now = datetime.now(UTC)

    for product_id, data in scores.items():
        product = data["product"]
        matched_fields = data["fields"]
        product_score = data["score"]

        # 4. STORE REPUTATION
        store_rating = store_ratings.get(product.store_id)
        if store_rating:
            product_score += store_rating * 0.1
            matched_fields.append("trusted store")

        # 5. PRODUCT POPULARITY
        product_score += min(view_counts.get(product_id, 0) * weights.popularity_boost, 5.0)

        # 6. PRODUCT RATING
        if product.rating:
            product_score += product.rating * weights.rating_boost
            matched_fields.append(f"{product.rating}★")

        # 7. RECENCY (products added in last 30 days)
        if product.created_at:
            days_old = (now - product.created_at).days
            if days_old < 30:
                product_score += weights.recency_boost * (30 - days_old)
                matched_fields.append("new")

        # 8. CLICK LEARNING (what shoppers who searched clicked)
        if user_id:
            product_score += min(click_counts.get(product_id, 0) * weights.click_boost, 3.0)

        data["score"] = product_score
        data["reason"] = ", ".join(matched_fields[:3])

    sorted_results = sorted(scores.items(), key=lambda x: x[1]["score"], reverse=True)

    return [
        SearchResult(
            product_id=product_id,
            relevance_score=data["score"],
            reason=data["reason"] or "Matches your search",
        )
        for product_id, data in sorted_results[:limit]
    ]


def _event_counts(db: Session, product_ids: list[str], event_types: tuple[str, ...]) -> dict[str, int]:
    """How many of these events each product has, in one grouped query."""
    if not product_ids:
        return {}
    return dict(
        db.execute(
            select(UserBehaviorEvent.product_id, func.count(UserBehaviorEvent.id))
            .where(
                UserBehaviorEvent.product_id.in_(product_ids),
                UserBehaviorEvent.event_type.in_(event_types),
            )
            .group_by(UserBehaviorEvent.product_id)
        ).all()
    )


def get_trending_search_terms(db: Session, hours: int = 24) -> list[str]:
    """Get trending search terms (what people are searching for NOW).

    Helps admin understand customer interest.
    """
    cutoff = datetime.now(UTC) - timedelta(hours=hours)

    trending = db.execute(
        select(
            UserBehaviorEvent.search_query,
            func.count(UserBehaviorEvent.id).label("search_count"),
        )
        .where(
            UserBehaviorEvent.event_type == "search_query",
            UserBehaviorEvent.created_at >= cutoff,
            UserBehaviorEvent.search_query.isnot(None),
        )
        .group_by(UserBehaviorEvent.search_query)
        .order_by(func.count(UserBehaviorEvent.id).desc())
        .limit(20)
    ).all()

    return [query for query, _ in trending]


def get_search_performance(db: Session, search_query: str) -> dict:
    """Get performance metrics for a search query.

    Admin can use this to understand:
    - How many people searched for this
    - How many clicked results
    - Conversion rate
    """
    search_events = db.execute(
        select(func.count(UserBehaviorEvent.id))
        .where(
            UserBehaviorEvent.event_type == "search_query",
            UserBehaviorEvent.search_query == search_query,
        )
    ).scalar() or 0

    click_events = db.execute(
        select(func.count(UserBehaviorEvent.id))
        .where(
            UserBehaviorEvent.event_type == "search_result_click",
            UserBehaviorEvent.search_query == search_query,
        )
    ).scalar() or 0

    click_through_rate = (
        (click_events / search_events * 100) if search_events > 0 else 0
    )

    return {
        "search_query": search_query,
        "total_searches": search_events,
        "result_clicks": click_events,
        "click_through_rate": round(click_through_rate, 1),
    }
