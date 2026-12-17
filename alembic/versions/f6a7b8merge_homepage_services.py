"""Rejoin the homepage-layout and services-taxonomy branches.

Two features were built in parallel and each added a migration directly on
top of `c3d4e5category_min_price`: the storefront homepage layout tables and
the service category taxonomy. Neither is wrong, and neither knew about the
other -- that is simply what branching looks like.

Merged together they leave Alembic with two heads, and `alembic upgrade head`
refuses to guess between them. That matters more here than in most projects:
the API image runs `scripts/migrate.py` *before* uvicorn starts, so a
refusal is not a warning in a log, it is a container that exits. Coolify then
keeps the previous one running and the deploy silently does not take.

This revision has no schema of its own. It exists only to state that the two
branches are one again, so there is a single head to upgrade to.

Deliberately empty in both directions. The two parents own their own tables
and their own rollbacks; a merge point that tried to undo anything would be
undoing work it did not do.

Revision ID: f6a7b8merge_homepage_services
Revises: d4e5f6homepage_layout, e5f6a7services_taxonomy
"""

from __future__ import annotations

revision = "f6a7b8merge_homepage_services"
down_revision = ("d4e5f6homepage_layout", "e5f6a7services_taxonomy")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Nothing to do: a merge point, not a change."""


def downgrade() -> None:
    """Nothing to undo: each parent owns its own rollback."""
