"""Backfill approved providers' trades from their applications (UX-019 legacy).

Approval did not copy the trades an applicant picked (service_category_ids)
onto the store until a86cdca. Providers approved before that have an empty
provider_category_ids, so they are missing from the provider review queue and
the services page asks for their trade again.

Additive only: fills provider_category_ids where it is empty (matching
categories by slug or id) and provider_applied_at where neither it nor
provider_reviewed_at is set. Nothing is overwritten or deleted. The
downgrade is a no-op, because a backfilled value cannot be told apart from
one the vendor set later.

Revision ID: o7p8q9providertrades
Revises: n6o7p8contactconfirmed
"""

from __future__ import annotations

from alembic import op

revision = "o7p8q9providertrades"
down_revision = "n6o7p8contactconfirmed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (a.user_id) a.user_id, a.service_category_ids, a.submitted_at
            FROM vendor_applications a
            WHERE a.status::text = 'approved'
              AND coalesce(array_length(a.service_category_ids, 1), 0) > 0
            ORDER BY a.user_id, a.reviewed_at DESC NULLS LAST, a.submitted_at DESC NULLS LAST
        ),
        trades AS (
            SELECT l.user_id, l.submitted_at,
                   (SELECT array_agg(DISTINCT c.id ORDER BY c.id)
                      FROM service_categories c
                     WHERE c.slug = ANY(l.service_category_ids) OR c.id = ANY(l.service_category_ids)) AS ids
            FROM latest l
        )
        UPDATE stores s
           SET provider_category_ids = t.ids,
               provider_applied_at = CASE
                   WHEN s.provider_applied_at IS NULL AND s.provider_reviewed_at IS NULL
                   THEN coalesce(t.submitted_at, now())
                   ELSE s.provider_applied_at END
          FROM trades t
         WHERE s.vendor_user_id = t.user_id
           AND 'services' = ANY(coalesce(s.offerings, '{}'))
           AND coalesce(array_length(s.provider_category_ids, 1), 0) = 0
           AND t.ids IS NOT NULL
        """
    )


def downgrade() -> None:
    pass
