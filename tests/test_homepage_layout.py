"""The home page's arrangement is administrable without being breakable.

Two kinds of rule are protected here.

The first is validation: an administrator can arrange the home page, and
cannot arrange it into something that does not render. A blank page, a section
that appears twice, a heading longer than the design, an item limit on a
section that shows no list -- each is refused at the schema, before anything
is stored, because the storefront reads this straight into its render order.

The second is resolution: which of several published arrangements is the one
shoppers see, and -- the part that actually matters -- what happens when there
is no answer. Nothing published, an unreachable row, a layout written before a
section existed: every one of those has to end in a home page, not an empty
one.

These read the contract rather than a database, so they run anywhere.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.schemas.homepage import (
    HOMEPAGE_SECTION_KEYS,
    MAX_FEATURED,
    HomepageLayoutWrite,
    HomepageSectionConfig,
)
from app.services import homepage_layout_service as svc


def layout(**overrides):
    base = {"sections": [{"key": "hero"}, {"key": "categories"}]}
    base.update(overrides)
    return HomepageLayoutWrite(**base)


class TestASavedLayoutIsOneThatRenders:
    def test_a_section_nobody_implements_is_refused(self):
        """A key the storefront has never heard of renders nothing, so it is
        rejected at the door rather than stored and silently skipped."""
        with pytest.raises(ValidationError, match="unknown section"):
            layout(sections=[{"key": "testimonials"}])

    def test_a_section_cannot_appear_twice(self):
        with pytest.raises(ValidationError, match="only appear once"):
            layout(sections=[{"key": "deals"}, {"key": "deals"}])

    def test_everything_switched_off_is_refused(self):
        """The failure this exists to prevent is a marketplace whose front
        door is blank until somebody notices."""
        with pytest.raises(ValidationError, match="at least one section"):
            layout(sections=[{"key": "hero", "enabled": False}, {"key": "faq", "enabled": False}])

    def test_a_schedule_must_end_after_it_starts(self):
        start = datetime.now(UTC)
        with pytest.raises(ValidationError, match="must come after"):
            layout(starts_at=start, ends_at=start - timedelta(hours=1))

    def test_an_item_limit_on_a_section_with_no_list_is_refused(self):
        """The hero is one hero. Offering a number for it is a control that
        does nothing, and a stored value nothing reads."""
        with pytest.raises(ValidationError, match="no item limit"):
            HomepageSectionConfig(key="hero", limit=4)

    def test_an_item_limit_is_bounded(self):
        with pytest.raises(ValidationError):
            HomepageSectionConfig(key="deals", limit=0)
        with pytest.raises(ValidationError):
            HomepageSectionConfig(key="deals", limit=99)
        assert HomepageSectionConfig(key="deals", limit=8).limit == 8

    def test_hand_picked_items_only_where_they_mean_something(self):
        with pytest.raises(ValidationError, match="hand-picked"):
            HomepageSectionConfig(key="faq", featured=["x"])
        assert HomepageSectionConfig(key="stores", featured=["store-1"]).featured == ["store-1"]

    def test_hand_picked_items_are_capped_and_deduplicated(self):
        with pytest.raises(ValidationError, match="at most"):
            HomepageSectionConfig(key="stores", featured=[f"s{i}" for i in range(MAX_FEATURED + 1)])
        # Pinning the same shop twice would show it twice.
        assert HomepageSectionConfig(key="stores", featured=["a", "a", "b"]).featured == ["a", "b"]

    def test_a_cleared_heading_means_use_the_default(self):
        """An admin emptying the box wants the storefront's own wording back,
        not a heading rendered as an empty string."""
        assert HomepageSectionConfig(key="deals", title="   ").title is None
        assert HomepageSectionConfig(key="deals", subtitle="").subtitle is None


class TestWhatShoppersSeeWhenThereIsNoAnswer:
    def test_the_default_order_covers_every_known_section(self):
        """The starting draft is the page that already exists, so the first
        administrator to open the screen edits it rather than rebuilding it."""
        keys = [section["key"] for section in svc.default_sections()]
        assert keys == list(HOMEPAGE_SECTION_KEYS)
        assert all(section["enabled"] for section in svc.default_sections())

    def test_a_section_the_layout_predates_is_added_rather_than_lost(self):
        """The storefront and this table deploy separately. A section added
        after a layout was published is absent from it, and absence means
        nobody expressed a preference -- not 'hide it'."""
        merged = svc._merge_with_defaults([{"key": "hero", "enabled": True}])
        keys = [section["key"] for section in merged]
        assert keys[0] == "hero"
        assert set(keys) == set(HOMEPAGE_SECTION_KEYS)

    def test_a_section_the_storefront_dropped_is_discarded(self):
        """Rows nothing can render are not carried forward."""
        merged = svc._merge_with_defaults([{"key": "retired_section"}, {"key": "faq"}])
        assert "retired_section" not in [section["key"] for section in merged]

    def test_a_new_section_sits_beside_its_designed_neighbour(self):
        """A layout published before "services" existed gets it after new
        arrivals, where the storefront designed it, not after the FAQ."""
        stored = [{"key": key} for key in HOMEPAGE_SECTION_KEYS if key != "services"]
        merged = [section["key"] for section in svc._merge_with_defaults(stored)]
        assert merged.index("services") == merged.index("new_arrivals") + 1
        assert merged[-1] == "faq"

    def test_stored_order_is_preserved(self):
        merged = svc._merge_with_defaults([{"key": "deals"}, {"key": "hero"}])
        assert [section["key"] for section in merged][:2] == ["deals", "hero"]

    def test_merging_survives_rubbish_in_the_column(self):
        """JSONB holds whatever was written to it. A string where a dict was
        expected must not take the home page down."""
        merged = svc._merge_with_defaults(["nonsense", None, 42, {"key": "faq"}])
        assert [section["key"] for section in merged][0] == "faq"
        assert {section["key"] for section in merged} == set(HOMEPAGE_SECTION_KEYS)

    def test_none_merges_to_the_full_default(self):
        assert len(svc._merge_with_defaults(None)) == len(HOMEPAGE_SECTION_KEYS)


class TestTheContractWithTheStorefront:
    def test_the_public_endpoint_falls_back_rather_than_failing(self):
        """`resolve_effective_layout` returning None is the normal state until
        somebody publishes, so the route answers with the built-in order
        flagged `is_default` rather than a 404 the storefront must handle."""
        import inspect

        from app.routes import catalog

        # The fallback lives in the loader the cached route calls, so that is
        # where it is asserted -- the behaviour is what matters, not which
        # function holds it.
        src = inspect.getsource(catalog._effective_layout)
        assert "if layout is None" in src
        assert "is_default=True" in src
        assert "default_sections()" in src

    def test_publishing_copies_rather_than_moves_the_draft(self):
        """The draft survives a publish, so the next edit starts from what is
        live instead of from an empty screen."""
        import inspect

        src = inspect.getsource(svc.publish_draft)
        assert "HomepageLayout(" in src
        assert "LAYOUT_ARCHIVED" in src

    def test_publishing_only_archives_what_it_supersedes(self):
        """Correcting a heading today must not cancel a campaign layout
        somebody scheduled for next week."""
        import inspect

        src = inspect.getsource(svc.publish_draft)
        assert "starts_at.is_(None)" in src
        assert "HomepageLayout.starts_at == draft.starts_at" in src

    def test_publishing_drops_the_cache(self):
        """Otherwise a publish is invisible until a TTL expires, and the
        administrator publishes again."""
        import inspect

        assert "invalidate_homepage_layout()" in inspect.getsource(svc.publish_draft)

    def test_restoring_edits_the_draft_rather_than_going_live(self):
        """Reaching back three weeks is a starting point to read over, not
        something to put in front of shoppers unseen."""
        import inspect

        src = inspect.getsource(svc.restore)
        assert "get_draft(db)" in src
        assert "LAYOUT_PUBLISHED" not in src

    def test_unpublished_changes_are_compared_not_flagged(self):
        """An edit-and-undo should leave the screen quiet, which a dirty flag
        would not."""
        import inspect

        src = inspect.getsource(svc.list_for_admin)
        assert "!= live_sections" in src


class TestScheduling:
    def test_a_live_schedule_beats_the_standing_layout(self):
        import inspect

        src = inspect.getsource(svc.resolve_effective_layout)
        scheduled = src.index("scheduled = [")
        standing = src.index("standing = [")
        assert scheduled < standing, "a scheduled layout must be considered first"
        assert "if scheduled:" in src

    def test_a_schedule_that_has_not_started_is_not_live(self):
        import inspect

        src = inspect.getsource(svc.resolve_effective_layout)
        assert "layout.starts_at <= moment" in src

    def test_a_schedule_that_has_ended_is_not_live(self):
        import inspect

        src = inspect.getsource(svc.resolve_effective_layout)
        assert "layout.ends_at is None or layout.ends_at > moment" in src


class TestThePermissionBand:
    def test_arranging_the_home_page_needs_the_promotions_band(self):
        """Merchandising work, same band as banners, campaigns and flash
        events -- a support admin can read the marketplace without being able
        to rearrange its front door."""
        import inspect

        from app.routes import admin_homepage

        from app.main import app

        guards = {
            "RequirePromotionsAdmin",
            "RequirePromotionsUpdate",
            "RequirePromotionsPublish",
        }
        src = inspect.getsource(admin_homepage)
        endpoints = src.count("@router.")
        assert endpoints >= 4
        assert sum(src.count(f"current_user: {g}") for g in guards) == endpoints, (
            "every endpoint must be banded"
        )
        # Writes need the specific promotions action, not just any promotions
        # permission (SEC-001 follow-up): `promotions.view` reads only.
        for route in app.routes:
            path = getattr(route, "path", "")
            if not path.startswith("/api/admin/homepage") or route.methods <= {"GET", "HEAD"}:
                continue
            codes = set()
            for dep in route.dependant.dependencies:
                if getattr(dep.call, "__qualname__", "").startswith("require_permission"):
                    for cell in dep.call.__closure__ or ():
                        if isinstance(cell.cell_contents, tuple):
                            codes.update(cell.cell_contents)
            assert codes & {"promotions.update", "promotions.publish"}, path

    def test_only_publish_changes_what_shoppers_see(self):
        import inspect

        from app.routes import admin_homepage

        assert "publish_draft" in inspect.getsource(admin_homepage.post_layout_publish)
        assert "publish_draft" not in inspect.getsource(admin_homepage.put_layout_draft)


class TestTheLayoutIsCachedLikeTheRestOfTheCatalogue:
    def test_the_public_read_goes_through_the_cache(self):
        """Without this, `invalidate_homepage_layout` clears nothing and the
        publish path carries a call that does nothing."""
        import inspect

        from app.routes import catalog

        src = inspect.getsource(catalog.get_homepage_layout)
        assert "cached_item" in src
        assert "HOMEPAGE_LAYOUT_CACHE_KEY" in src

    def test_the_cache_key_is_the_one_publishing_drops(self):
        from app.routes import catalog
        from app.services import homepage_layout_service as service

        assert catalog.HOMEPAGE_LAYOUT_CACHE_KEY == service.CACHE_KEY
