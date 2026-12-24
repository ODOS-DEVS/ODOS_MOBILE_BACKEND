"""One search across the site: suggestions grouped by kind, and "did you mean".

Products, services, stores, categories and published Resources articles are
matched with the same visibility rules each surface already applies on its
own, so the suggestions panel can never show something its destination page
would refuse.

Did you mean
------------
The vocabulary is every word of every title a shopper can currently see:
live products, open stores, public services, active product and service
categories, and published public resources. A query word that is already in
that vocabulary is left alone; one that is not is replaced by the closest word
in it, ranked by `pg_trgm` similarity when the extension is installed and by
an edit-distance ratio otherwise. Nothing is suggested unless at least one
word actually changed, and only when the query found fewer than
`FEW_RESULTS` hits.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import re
from dataclasses import dataclass

from sqlalchemy import func, or_, select, text, union_all
from sqlalchemy.orm import Session

from app.core.cache import cache_get_json, cache_set_json
from app.models import Category, Product, Resource, Service, ServiceCategory, Store, User
from app.services.inventory_service import (
    PLATFORM_STORE_SLUG,
    SELLABLE_STORE_STATUSES,
    customer_visible_product_filters,
)

logger = logging.getLogger(__name__)

SUGGEST_GROUPS = ("products", "services", "stores", "categories", "resources")
#: Below this many hits across every kind, a correction is offered.
FEW_RESULTS = 3
#: Words shorter than this are never corrected: "tv" has no useful neighbours.
MIN_WORD = 3
MAX_QUERY_WORDS = 6
#: Below this similarity a "correction" is a different word, not a typo.
TRGM_THRESHOLD = 0.35
FALLBACK_THRESHOLD = 0.7
DID_YOU_MEAN_TTL = 600

_WORD_SPLIT = re.compile(r"[^\w]+", re.UNICODE)
_trgm_available: bool | None = None


def normalise_query(q: str) -> str:
    return " ".join((q or "").split())[:120].strip()


def query_words(q: str) -> list[str]:
    return [w for w in _WORD_SPLIT.split(normalise_query(q).lower()) if w][:MAX_QUERY_WORDS]


# --------------------------------------------------------------------------
# Visibility, shared by suggestions, hit counts and the vocabulary
# --------------------------------------------------------------------------


def _visible_store_clauses() -> list:
    return [
        Store.is_active.is_(True),
        Store.status.in_(SELLABLE_STORE_STATUSES),
        Store.deleted_at.is_(None),
        Store.slug != PLATFORM_STORE_SLUG,
    ]


def _public_service_clauses() -> list:
    return [
        Service.status == "active",
        Service.store_id.in_(
            select(Store.id).where(Store.is_active.is_(True), Store.offerings.any("services"))
        ),
    ]


def _public_resource_clauses() -> list:
    from app.controllers.resource_controller import public_clauses

    return public_clauses()


def _product_text_match(q: str):
    """The candidate rule of the product search (enhanced_search_service)."""
    words = [w for w in q.lower().split() if w]
    return or_(
        *(Product.title.icontains(w, autoescape=True) for w in words),
        Product.description.icontains(q.lower(), autoescape=True),
        Product.category.icontains(q.lower(), autoescape=True),
    )


def _service_text_match(q: str):
    return or_(
        Service.title.icontains(q, autoescape=True),
        Service.summary.icontains(q, autoescape=True),
        Service.description.icontains(q, autoescape=True),
    )


def _store_text_match(q: str):
    return or_(Store.title.icontains(q, autoescape=True), Store.category.icontains(q, autoescape=True))


# --------------------------------------------------------------------------
# Suggestions
# --------------------------------------------------------------------------


@dataclass
class SuggestResult:
    query: str
    products: list
    services: list[dict]
    stores: list[dict]
    categories: list[dict]
    resources: list[dict]
    total: int
    did_you_mean: str | None

    def as_dict(self) -> dict:
        return {
            "query": self.query,
            "products": self.products,
            "services": self.services,
            "stores": self.stores,
            "categories": self.categories,
            "resources": self.resources,
            "total": self.total,
            "did_you_mean": self.did_you_mean,
        }


def _suggest_services(db: Session, q: str, limit: int) -> list[dict]:
    rows = db.scalars(
        select(Service)
        .where(*_public_service_clauses(), _service_text_match(q))
        .order_by(Service.rating.desc().nulls_last(), Service.booking_count.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": s.id,
            "slug": s.slug,
            "title": s.title,
            "summary": s.summary,
            "image_url": s.image_url,
            "base_price": float(s.base_price or 0),
            "pricing_model": s.pricing_model,
            "currency": s.currency,
            "provider_name": s.store.title if s.store else None,
        }
        for s in rows
    ]


def _suggest_stores(db: Session, q: str, limit: int) -> list[dict]:
    rows = db.scalars(
        select(Store)
        .where(*_visible_store_clauses(), _store_text_match(q))
        .order_by(Store.rating.desc().nulls_last(), Store.title)
        .limit(limit)
    ).all()
    return [
        {
            "id": s.id,
            "slug": s.slug,
            "title": s.title,
            "category": s.category,
            "image_url": s.image_url,
            "city": s.city,
        }
        for s in rows
    ]


def _suggest_categories(db: Session, q: str, limit: int) -> list[dict]:
    rows = db.scalars(
        select(Category)
        .where(Category.is_active.is_(True), Category.title.icontains(q, autoescape=True))
        .order_by(Category.sort_order, Category.title)
        .limit(limit)
    ).all()
    return [{"id": c.id, "slug": c.slug, "title": c.title, "image_url": c.image_url} for c in rows]


def _suggest_resources(db: Session, q: str, user: User | None, limit: int) -> list[dict]:
    from app.controllers.resource_controller import _search_parts, viewer_audiences, visible_select

    match, rank = _search_parts(q)
    rows = db.scalars(
        visible_select(user, viewer_audiences(db, user))
        .where(match)
        .order_by(rank.desc(), Resource.published_at.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": str(r.id),
            "slug": r.slug,
            "kind": r.kind,
            "title": r.title,
            "summary": r.summary,
            "cover_image_url": r.cover_image_url or r.video_thumbnail_url,
            "reading_minutes": r.reading_minutes,
            "duration_seconds": r.duration_seconds,
            "is_members_only": r.is_members_only,
        }
        for r in rows
    ]


def _suggest_products(db: Session, q: str, user: User | None, limit: int) -> list:
    from app.controllers.catalog_controller import search_products

    result = search_products(db, q, user_id=user.id if user else None, limit=limit)
    return [row["product"] for row in result["results"]]


def count_hits(db: Session, q: str, cap: int = FEW_RESULTS) -> int:
    """How many things the query finds across every kind, counted up to `cap`.

    Cheap on purpose: only the decision "few or not" needs it.
    """
    from app.controllers.resource_controller import _search_parts

    q = normalise_query(q)
    if not q:
        return 0
    total = 0
    statements = [
        select(Product.id).where(customer_visible_product_filters(), _product_text_match(q)),
        select(Service.id).where(*_public_service_clauses(), _service_text_match(q)),
        select(Store.id).where(*_visible_store_clauses(), _store_text_match(q)),
        select(Category.id).where(Category.is_active.is_(True), Category.title.icontains(q, autoescape=True)),
        select(Resource.id).where(
            *_public_resource_clauses(), Resource.is_members_only.is_(False), _search_parts(q)[0]
        ),
    ]
    for statement in statements:
        total += len(db.execute(statement.limit(cap - total)).all())
        if total >= cap:
            break
    return total


def suggest(
    db: Session,
    q: str,
    *,
    user: User | None = None,
    include: tuple[str, ...] = SUGGEST_GROUPS,
    limit: int = 5,
) -> SuggestResult:
    q = normalise_query(q)
    empty = SuggestResult(q, [], [], [], [], [], 0, None)
    if len(q) < 2:
        return empty

    products = _suggest_products(db, q, user, limit + 1) if "products" in include else []
    services = _suggest_services(db, q, limit) if "services" in include else []
    stores = _suggest_stores(db, q, limit) if "stores" in include else []
    categories = _suggest_categories(db, q, limit) if "categories" in include else []
    resources = _suggest_resources(db, q, user, limit) if "resources" in include else []
    products = products[:limit]

    shown = len(products) + len(services) + len(stores) + len(categories) + len(resources)
    # Groups left out by the caller still count, or a panel that fetches
    # products elsewhere would be told "did you mean" over a page of results.
    hits = shown if set(include) >= set(SUGGEST_GROUPS) else max(shown, count_hits(db, q))
    did_you_mean = did_you_mean_for(db, q) if hits < FEW_RESULTS else None
    return SuggestResult(q, products, services, stores, categories, resources, shown, did_you_mean)


# --------------------------------------------------------------------------
# Did you mean
# --------------------------------------------------------------------------


def trgm_available(db: Session) -> bool:
    """Whether pg_trgm is installed. Checked once per process; the migration
    creates it when it can, and the fallback covers a server that refused."""
    global _trgm_available
    if _trgm_available is None:
        try:
            _trgm_available = bool(
                db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")).scalar()
            )
        except Exception:  # noqa: BLE001 - treat an unreadable catalogue as "not installed"
            _trgm_available = False
    return bool(_trgm_available)


def _vocabulary_subquery():
    """Distinct visible title words with how often each occurs."""

    def words(column):
        return func.regexp_split_to_table(func.lower(column), r"[^[:alnum:]]+").label("w")

    parts = union_all(
        select(words(Product.title)).where(customer_visible_product_filters()),
        select(words(Store.title)).where(*_visible_store_clauses()),
        select(words(Service.title)).where(*_public_service_clauses()),
        select(words(Category.title)).where(Category.is_active.is_(True)),
        select(words(ServiceCategory.title)).where(ServiceCategory.is_active.is_(True)),
        select(words(Resource.title)).where(*_public_resource_clauses()),
    ).subquery("vocab_words")
    return (
        select(parts.c.w.label("word"), func.count().label("freq"))
        .where(func.length(parts.c.w) >= MIN_WORD)
        .group_by(parts.c.w)
        .subquery("vocab")
    )


def _closest_trgm(db: Session, vocab, word: str) -> str | None:
    score = func.similarity(vocab.c.word, word)
    row = db.execute(
        select(vocab.c.word, score.label("score"))
        .where(score >= TRGM_THRESHOLD)
        .order_by(score.desc(), vocab.c.freq.desc(), vocab.c.word)
        .limit(1)
    ).first()
    return row.word if row else None


def closest_by_edit_distance(word: str, vocabulary: dict[str, int]) -> str | None:
    """The fallback ranking: difflib's ratio, ties broken by how common a word is."""
    best: tuple[float, int, str] | None = None
    for candidate, freq in vocabulary.items():
        if abs(len(candidate) - len(word)) > 3:
            continue
        ratio = difflib.SequenceMatcher(None, word, candidate).ratio()
        if ratio < FALLBACK_THRESHOLD:
            continue
        key = (ratio, freq, candidate)
        if best is None or (key[0], key[1]) > (best[0], best[1]):
            best = key
    return best[2] if best else None


def correct_words(
    words: list[str],
    known: set[str],
    closest,
) -> str | None:
    """Replace unknown words with their closest known neighbour.

    Pure: the lookup is passed in, which is what lets the rule be tested
    without a database. Returns None when nothing changed.
    """
    changed = False
    out: list[str] = []
    for word in words:
        if len(word) < MIN_WORD or word.isdigit() or word in known:
            out.append(word)
            continue
        replacement = closest(word)
        if replacement and replacement != word:
            out.append(replacement)
            changed = True
        else:
            out.append(word)
    return " ".join(out) if changed else None


def did_you_mean_for(db: Session, q: str, *, use_trgm: bool | None = None) -> str | None:
    words = query_words(q)
    if not any(len(w) >= MIN_WORD and not w.isdigit() for w in words):
        return None

    cache_key = "search:dym:" + hashlib.sha256(" ".join(words).encode()).hexdigest()[:24]
    cached = cache_get_json(cache_key)
    if isinstance(cached, dict):
        return cached.get("v")

    vocab = _vocabulary_subquery()
    if use_trgm is None:
        use_trgm = trgm_available(db)
    try:
        # A savepoint, so a failing correction cannot abort the caller's transaction.
        with db.begin_nested():
            suggestion = _correct(db, vocab, words, use_trgm)
    except Exception:  # noqa: BLE001 - a correction is a nicety, never a reason to fail search
        logger.exception("did-you-mean failed for %r", q[:60])
        return None

    cache_set_json(cache_key, {"v": suggestion}, DID_YOU_MEAN_TTL)
    return suggestion


def _correct(db: Session, vocab, words: list[str], use_trgm: bool) -> str | None:
    known = set(db.scalars(select(vocab.c.word).where(vocab.c.word.in_(words))).all())
    if use_trgm:
        return correct_words(words, known, lambda w: _closest_trgm(db, vocab, w))
    vocabulary = {
        row.word: row.freq for row in db.execute(select(vocab.c.word, vocab.c.freq).limit(50_000))
    }
    return correct_words(words, known, lambda w: closest_by_edit_distance(w, vocabulary))
