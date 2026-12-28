"""Reading, editing and publishing the home page's arrangement.

Three ideas carry this module:

**The draft is a working copy.** Editing never touches what shoppers see.
There is exactly one draft, enforced by a partial unique index rather than by
convention, because two drafts means two administrators quietly overwriting
each other.

**Publishing is a copy, not a move.** The draft stays where it is and a new
published row is written from it. The arrangement that was live becomes
`archived` rather than being deleted, so a publish that turns out badly can be
read back and restored instead of reconstructed from memory.

**Resolution prefers the most specific answer.** A scheduled layout whose
window contains now beats the standing one; the standing one beats nothing;
nothing means the storefront uses the order it was built with. That last step
is what stops an empty table, a failed query or an unreachable database from
emptying the home page.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.cache import cache_delete
from app.models.homepage import (
    LAYOUT_ARCHIVED,
    LAYOUT_DRAFT,
    LAYOUT_PUBLISHED,
    HomepageLayout,
)
from app.schemas.homepage import (
    HOMEPAGE_SECTION_KEYS,
    HOMEPAGE_SECTION_LABELS,
    SECTION_FEATURED_KIND,
    SECTIONS_WITH_LIMIT,
    HomepageLayoutWrite,
    HomepageSectionConfig,
)

#: The order the storefront is built with, used as the starting draft.
#:
#: Seeding the draft from this rather than leaving it empty means the first
#: administrator to open the screen sees the page they already have and edits
#: it, instead of being handed a blank list and having to rebuild the home
#: page before they can change one heading.
DEFAULT_SECTION_ORDER: tuple[str, ...] = HOMEPAGE_SECTION_KEYS

CACHE_KEY = "catalog:homepage-layout"


def invalidate_homepage_layout() -> None:
    """Drop the cached layout so a publish is visible without waiting out a TTL."""
    cache_delete(CACHE_KEY)


def default_sections() -> list[dict]:
    """Every known section, enabled, in the storefront's own order."""
    return [
        HomepageSectionConfig(key=key).model_dump(mode="json") for key in DEFAULT_SECTION_ORDER
    ]


def section_catalogue() -> list[dict]:
    """The vocabulary of sections, for the admin screen to render controls from."""
    return [
        {
            "key": key,
            "label": HOMEPAGE_SECTION_LABELS.get(key, key),
            "supports_limit": key in SECTIONS_WITH_LIMIT,
            "featured_kind": SECTION_FEATURED_KIND.get(key),
        }
        for key in HOMEPAGE_SECTION_KEYS
    ]


def _merge_with_defaults(stored: list[dict] | None) -> list[dict]:
    """Stored order first, then any section the layout has never heard of.

    The storefront and this table are deployed separately. A section added to
    the storefront after a layout was published is absent from it, and the
    honest reading of absence is "nobody has expressed a preference" -- so it
    appears, enabled, where it was designed to sit if its neighbours are still side by side and otherwise at the end, rather than vanishing because an older
    arrangement did not know about it.

    Unknown keys are dropped in the other direction: a section removed from
    the storefront leaves rows behind that nothing can render.
    """
    known = set(HOMEPAGE_SECTION_KEYS)
    rows = [row for row in (stored or []) if isinstance(row, dict) and row.get("key") in known]

    stored_keys = [row["key"] for row in rows]
    seen = set(stored_keys)
    for index, key in enumerate(HOMEPAGE_SECTION_KEYS):
        if key in seen:
            continue
        row = HomepageSectionConfig(key=key).model_dump(mode="json")
        # Where it was designed to sit, when that spot still exists: its
        # built-in neighbours stored side by side (a layout published before
        # "services" existed gets it between new arrivals and markets). In a
        # layout rearranged by hand there is no such spot, so it goes last.
        before = HOMEPAGE_SECTION_KEYS[index - 1] if index > 0 else None
        after = HOMEPAGE_SECTION_KEYS[index + 1] if index + 1 < len(HOMEPAGE_SECTION_KEYS) else None
        slot = None
        if before in stored_keys:
            following = stored_keys.index(before) + 1
            if following < len(stored_keys) and stored_keys[following] == after:
                slot = next(i for i, r in enumerate(rows) if r["key"] == before) + 1
        rows.insert(len(rows) if slot is None else slot, row)
        seen.add(key)
    return rows


def get_draft(db: Session) -> HomepageLayout:
    """The working copy, created from the storefront's own order on first use."""
    draft = db.scalar(select(HomepageLayout).where(HomepageLayout.status == LAYOUT_DRAFT))
    if draft:
        draft.sections = _merge_with_defaults(draft.sections)
        return draft

    draft = HomepageLayout(status=LAYOUT_DRAFT, sections=default_sections())
    db.add(draft)
    db.flush()
    return draft


def resolve_effective_layout(db: Session, *, now: datetime | None = None) -> HomepageLayout | None:
    """The arrangement shoppers should be seeing.

    A scheduled layout wins while its window contains `now`; the most recently
    started one wins if several do, so a correction published on top of a
    campaign takes effect. Outside every window the standing layout applies --
    the one published with no dates. `None` means nothing has been published,
    and the storefront should use the order it was built with.
    """
    moment = now or datetime.now(UTC)

    published = list(
        db.scalars(
            select(HomepageLayout)
            .where(HomepageLayout.status == LAYOUT_PUBLISHED)
            .order_by(HomepageLayout.starts_at.desc().nullslast(), HomepageLayout.published_at.desc())
        ).all()
    )

    scheduled = [
        layout
        for layout in published
        if layout.starts_at
        and layout.starts_at <= moment
        and (layout.ends_at is None or layout.ends_at > moment)
    ]
    if scheduled:
        return scheduled[0]

    standing = [layout for layout in published if layout.starts_at is None]
    return standing[0] if standing else None


def save_draft(
    db: Session, payload: HomepageLayoutWrite, *, admin_id: uuid.UUID | None
) -> HomepageLayout:
    """Replace the working copy. Does not change what shoppers see."""
    draft = get_draft(db)
    draft.sections = [section.model_dump(mode="json") for section in payload.sections]
    draft.starts_at = payload.starts_at
    draft.ends_at = payload.ends_at
    draft.note = payload.note
    draft.updated_by_id = admin_id
    db.flush()
    return draft


def publish_draft(db: Session, *, admin_id: uuid.UUID | None) -> HomepageLayout:
    """Make the working copy live, keeping what it replaced.

    Only the layout this one actually supersedes is archived. A standing
    publish retires the previous standing one and leaves future-dated
    schedules alone; a scheduled publish retires only an existing schedule
    with the same start. Archiving everything would silently cancel a campaign
    somebody scheduled last week because a heading was corrected today.
    """
    draft = get_draft(db)
    now = datetime.now(UTC)

    superseded = db.scalars(
        select(HomepageLayout).where(
            HomepageLayout.status == LAYOUT_PUBLISHED,
            HomepageLayout.starts_at.is_(None)
            if draft.starts_at is None
            else HomepageLayout.starts_at == draft.starts_at,
        )
    ).all()
    for layout in superseded:
        layout.status = LAYOUT_ARCHIVED

    published = HomepageLayout(
        status=LAYOUT_PUBLISHED,
        sections=list(draft.sections or []),
        starts_at=draft.starts_at,
        ends_at=draft.ends_at,
        note=draft.note,
        published_at=now,
        published_by_id=admin_id,
        updated_by_id=admin_id,
    )
    db.add(published)
    db.flush()
    invalidate_homepage_layout()
    return published


def restore(db: Session, layout_id: str, *, admin_id: uuid.UUID | None) -> HomepageLayout:
    """Copy an earlier arrangement back into the draft.

    Restoring edits rather than publishes, on purpose: coming back to a layout
    from three weeks ago is a starting point to look over, not something to put
    in front of shoppers before anybody has read it.
    """
    try:
        target_id = uuid.UUID(str(layout_id))
    except ValueError as error:
        raise ValueError("unknown layout") from error

    source = db.get(HomepageLayout, target_id)
    if source is None:
        raise ValueError("unknown layout")

    draft = get_draft(db)
    draft.sections = _merge_with_defaults(list(source.sections or []))
    draft.starts_at = source.starts_at
    draft.ends_at = source.ends_at
    draft.note = source.note
    draft.updated_by_id = admin_id
    db.flush()
    return draft


def list_for_admin(db: Session) -> dict:
    """The draft, the live layout, anything scheduled, and recent history."""
    draft = get_draft(db)
    live = resolve_effective_layout(db)
    now = datetime.now(UTC)

    published = list(
        db.scalars(
            select(HomepageLayout)
            .where(HomepageLayout.status == LAYOUT_PUBLISHED)
            .order_by(HomepageLayout.starts_at.asc().nullsfirst())
        ).all()
    )
    scheduled = [
        layout
        for layout in published
        if layout.starts_at and layout.starts_at > now and layout is not live
    ]

    history = list(
        db.scalars(
            select(HomepageLayout)
            .where(HomepageLayout.status.in_((LAYOUT_PUBLISHED, LAYOUT_ARCHIVED)))
            .order_by(HomepageLayout.published_at.desc().nullslast())
            .limit(10)
        ).all()
    )

    live_sections = list(live.sections or []) if live else None
    return {
        "draft": draft,
        "live": live,
        "scheduled": scheduled,
        "history": history,
        "catalogue": section_catalogue(),
        # Compared against the live arrangement rather than tracked with a
        # flag, so an edit-and-undo does not leave the screen insisting there
        # is something to publish.
        "has_unpublished_changes": list(draft.sections or []) != live_sections,
    }
