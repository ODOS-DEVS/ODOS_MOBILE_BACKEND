"""Keeping a vendor's chosen trade and the shopper's catalogue the same thing.

The application form used to offer eight labels written into the web bundle --
"Fashion & Accessories", "Electronics", "Home & Living" -- and the catalogue
carried none of them. A vendor picked "Electronics", the column stored
"Electronics", and no category of that name existed for a shopper to browse, so
the shop was filed under a heading that only the signup form believed in.

This module makes the taxonomy the single answer to "what do you sell?". The
form offers what the catalogue actually has, including the rows an admin has
switched off, and a dormant category chosen by an approved vendor is switched
back on rather than left hidden with a live shop sitting inside it.
"""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.cache import invalidate_catalog_categories
from app.models.catalog import Category

# `categories.slug` and `categories.id` are both String(50), and the id is
# built by prefixing the slug, so the slug has to leave room for the prefix.
_ID_PREFIX = "category-"
MAX_SLUG_LENGTH = 50 - len(_ID_PREFIX)
MAX_TITLE_LENGTH = 120

# Enough to name the category on a shopper's screen without an admin having to
# write copy before the vendor can be approved. An admin can edit it afterwards.
_PLACEHOLDER_SUBTITLE = "Browse what our shops are listing in this category."
# An existing key, so a new category renders with real artwork instead of a
# broken image. `image_key` is NOT NULL and the app falls back on it when
# `image_url` is empty.
_PLACEHOLDER_IMAGE_KEY = "bag"


def slugify_category(value: str) -> str:
    """`"Hair & Wigs"` -> `"hair-wigs"`, matching the rows already in the table."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower())
    return cleaned.strip("-")[:MAX_SLUG_LENGTH].strip("-")


def list_application_categories(db: Session) -> list[Category]:
    """Every category, switched on or not, in the order shoppers would see them.

    Deliberately wider than `list_catalog_categories`, which hides inactive rows
    because shoppers should not be sent to an empty aisle. An applicant is in the
    opposite position: a dormant category is exactly the one their shop might
    revive, so hiding it would push them towards a heading that fits less well.
    """
    return list(
        db.scalars(
            select(Category).order_by(
                Category.sort_order.asc(),
                Category.title.asc(),
            )
        ).all()
    )


def resolve_business_category(db: Session, raw: str | None) -> Category | None:
    """Find the category a submitted value means, by slug or by name.

    The web form sends a slug. The mobile app sends the title it displayed, and
    older builds send a label that was never a category at all -- hence both
    lookups and a `None` that callers handle rather than an exception.
    """
    value = (raw or "").strip()
    if not value:
        return None

    by_slug = db.scalars(
        select(Category).where(Category.slug == slugify_category(value))
    ).first()
    if by_slug is not None:
        return by_slug

    return db.scalars(
        select(Category).where(func.lower(Category.title) == value.lower())
    ).first()


def canonical_category_title(db: Session, raw: str | None) -> str | None:
    """The catalogue's own spelling of a submitted category, if it knows it.

    Stored on the application so admin screens and `stores.category` read a
    title a shopper would recognise, rather than the slug the form posted.
    """
    category = resolve_business_category(db, raw)
    return category.title if category is not None else None


def _next_sort_order(db: Session) -> int:
    highest = db.scalar(select(func.max(Category.sort_order)))
    return int(highest or 0) + 1


def _unique_slug(db: Session, base: str) -> str:
    """A free slug near `base`, since the column is unique and the id derives from it."""
    slug = base or "category"
    suffix = 2
    while db.scalars(select(Category.id).where(Category.slug == slug)).first():
        tail = f"-{suffix}"
        slug = f"{base[: MAX_SLUG_LENGTH - len(tail)]}{tail}"
        suffix += 1
    return slug


def activate_business_category(db: Session, raw: str | None) -> Category | None:
    """Make the chosen category one a shopper can actually browse.

    Called when a vendor is approved, not when they apply. An application that is
    still pending -- or gets rejected -- would otherwise light up a category with
    no shop behind it, and a shopper tapping it would find an empty aisle. By
    approval time the store is being created in that category, so there is
    something to see.

    Flushes the categories cache, because `/catalog/categories` is served from a
    TTL cache and a newly activated row would otherwise stay invisible for the
    rest of the window.
    """
    value = (raw or "").strip()
    if not value:
        return None

    category = resolve_business_category(db, value)
    changed = False

    if category is None:
        # Nothing in the taxonomy matches. Older clients post a free-text label,
        # so the alternative is a store filed under a heading that exists
        # nowhere -- which is the bug this module exists to end.
        slug = _unique_slug(db, slugify_category(value))
        category = Category(
            id=f"{_ID_PREFIX}{slug}"[:50],
            slug=slug,
            title=value[:MAX_TITLE_LENGTH],
            subtitle=_PLACEHOLDER_SUBTITLE,
            image_key=_PLACEHOLDER_IMAGE_KEY,
            sort_order=_next_sort_order(db),
            is_active=True,
        )
        db.add(category)
        changed = True
    elif not category.is_active:
        category.is_active = True
        changed = True

    if changed:
        db.flush()
        invalidate_catalog_categories()

    return category
