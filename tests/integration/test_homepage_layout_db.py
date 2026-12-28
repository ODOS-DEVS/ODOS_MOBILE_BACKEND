"""The home page arrangement, against a real Postgres.

The contract tests next door read the source. These exercise the parts that
only exist in the database: the partial unique index that keeps one draft, the
JSONB round trip, and which of several published rows actually wins at a given
moment.

Skipped automatically when no TEST_DATABASE_URL is configured -- see
`tests/integration/conftest.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.homepage import LAYOUT_ARCHIVED, LAYOUT_PUBLISHED, HomepageLayout
from app.schemas.homepage import HomepageLayoutWrite
from app.services import homepage_layout_service as svc


def write(sections, **kwargs) -> HomepageLayoutWrite:
    return HomepageLayoutWrite(sections=sections, **kwargs)


class TestTheDraft:
    def test_the_first_read_seeds_the_page_that_already_exists(self, db):
        """An administrator opening the screen for the first time should find
        their current home page to edit, not an empty list to rebuild."""
        draft = svc.get_draft(db)
        assert draft.status == "draft"
        assert [s["key"] for s in draft.sections] == [s["key"] for s in svc.default_sections()]

    def test_reading_twice_does_not_make_two_drafts(self, db):
        first = svc.get_draft(db)
        second = svc.get_draft(db)
        assert first.id == second.id

    def test_the_database_refuses_a_second_draft(self, db):
        """Enforced by a partial unique index rather than by convention: two
        drafts means two administrators overwriting each other's work."""
        svc.get_draft(db)
        db.add(HomepageLayout(status="draft", sections=[]))
        with pytest.raises(IntegrityError):
            db.flush()

    def test_saving_a_draft_survives_the_json_round_trip(self, db):
        svc.save_draft(
            db,
            write(
                [
                    {"key": "deals", "title": "Bargains", "limit": 6, "featured": ["p1", "p2"]},
                    {"key": "hero", "enabled": False},
                ]
            ),
            admin_id=None,
        )
        db.expire_all()
        draft = svc.get_draft(db)
        deals = next(s for s in draft.sections if s["key"] == "deals")
        assert deals["title"] == "Bargains"
        assert deals["limit"] == 6
        assert deals["featured"] == ["p1", "p2"]
        assert next(s for s in draft.sections if s["key"] == "hero")["enabled"] is False


class TestPublishing:
    def test_nothing_published_means_the_storefront_decides(self, db):
        assert svc.resolve_effective_layout(db) is None

    def test_publishing_makes_the_draft_live_and_keeps_it(self, db):
        svc.save_draft(db, write([{"key": "deals", "title": "Bargains"}]), admin_id=None)
        svc.publish_draft(db, admin_id=None)

        live = svc.resolve_effective_layout(db)
        assert live is not None
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Bargains"
        # The draft is still there to edit, rather than consumed by publishing.
        assert svc.get_draft(db) is not None

    def test_publishing_twice_archives_only_the_one_it_replaced(self, db):
        svc.save_draft(db, write([{"key": "deals", "title": "First"}]), admin_id=None)
        svc.publish_draft(db, admin_id=None)
        svc.save_draft(db, write([{"key": "deals", "title": "Second"}]), admin_id=None)
        svc.publish_draft(db, admin_id=None)

        live = svc.resolve_effective_layout(db)
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Second"

        archived = db.query(HomepageLayout).filter_by(status=LAYOUT_ARCHIVED).all()
        assert len(archived) == 1
        assert next(s for s in archived[0].sections if s["key"] == "deals")["title"] == "First"

    def test_a_standing_publish_leaves_a_future_campaign_alone(self, db):
        """Correcting a heading today must not cancel next week's campaign."""
        soon = datetime.now(UTC) + timedelta(days=7)
        svc.save_draft(
            db,
            write([{"key": "deals", "title": "Black Friday"}], starts_at=soon),
            admin_id=None,
        )
        svc.publish_draft(db, admin_id=None)

        svc.save_draft(db, write([{"key": "deals", "title": "Everyday"}]), admin_id=None)
        svc.publish_draft(db, admin_id=None)

        still_scheduled = (
            db.query(HomepageLayout)
            .filter(HomepageLayout.status == LAYOUT_PUBLISHED, HomepageLayout.starts_at.isnot(None))
            .all()
        )
        assert len(still_scheduled) == 1
        assert next(s for s in still_scheduled[0].sections if s["key"] == "deals")["title"] == "Black Friday"


class TestWhichLayoutWins:
    def _publish(self, db, title, **kwargs):
        svc.save_draft(db, write([{"key": "deals", "title": title}], **kwargs), admin_id=None)
        return svc.publish_draft(db, admin_id=None)

    def test_a_running_schedule_beats_the_standing_layout(self, db):
        now = datetime.now(UTC)
        self._publish(db, "Everyday")
        self._publish(db, "Campaign", starts_at=now - timedelta(hours=1), ends_at=now + timedelta(days=1))

        live = svc.resolve_effective_layout(db, now=now)
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Campaign"

    def test_before_it_starts_the_standing_layout_applies(self, db):
        now = datetime.now(UTC)
        self._publish(db, "Everyday")
        self._publish(db, "Campaign", starts_at=now + timedelta(days=2))

        live = svc.resolve_effective_layout(db, now=now)
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Everyday"

    def test_after_it_ends_the_standing_layout_returns(self, db):
        """The point of scheduling: the campaign undoes itself."""
        now = datetime.now(UTC)
        self._publish(db, "Everyday")
        self._publish(
            db, "Campaign", starts_at=now - timedelta(days=5), ends_at=now - timedelta(days=1)
        )

        live = svc.resolve_effective_layout(db, now=now)
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Everyday"

    def test_a_schedule_with_no_standing_layout_still_ends_somewhere(self, db):
        now = datetime.now(UTC)
        self._publish(db, "Campaign", starts_at=now - timedelta(days=5), ends_at=now - timedelta(days=1))
        # Nothing applies, which the storefront reads as "use your own order".
        assert svc.resolve_effective_layout(db, now=now) is None


class TestRestoring:
    def test_restoring_loads_an_old_arrangement_into_the_draft(self, db):
        svc.save_draft(db, write([{"key": "deals", "title": "Original"}]), admin_id=None)
        first = svc.publish_draft(db, admin_id=None)
        svc.save_draft(db, write([{"key": "deals", "title": "Replacement"}]), admin_id=None)
        svc.publish_draft(db, admin_id=None)

        svc.restore(db, str(first.id), admin_id=None)

        draft = svc.get_draft(db)
        assert next(s for s in draft.sections if s["key"] == "deals")["title"] == "Original"
        # Restoring edits; it does not put the old page in front of shoppers.
        live = svc.resolve_effective_layout(db)
        assert next(s for s in live.sections if s["key"] == "deals")["title"] == "Replacement"

    def test_restoring_something_that_does_not_exist_is_refused(self, db):
        with pytest.raises(ValueError, match="unknown layout"):
            svc.restore(db, "11111111-1111-1111-1111-111111111111", admin_id=None)

    def test_a_malformed_id_is_refused_rather_than_crashing(self, db):
        with pytest.raises(ValueError, match="unknown layout"):
            svc.restore(db, "not-a-uuid", admin_id=None)


class TestTheAdminWorkspace:
    def test_unpublished_changes_are_reported_and_then_are_not(self, db):
        svc.save_draft(db, write([{"key": "deals", "title": "Edited"}]), admin_id=None)
        assert svc.list_for_admin(db)["has_unpublished_changes"] is True

        svc.publish_draft(db, admin_id=None)
        db.expire_all()
        assert svc.list_for_admin(db)["has_unpublished_changes"] is False
