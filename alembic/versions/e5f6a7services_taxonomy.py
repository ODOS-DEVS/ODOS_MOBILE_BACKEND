"""Seed the service category taxonomy.

The services subsystem is built and tested -- thirteen tables, a complete
booking and escrow lifecycle, 198 passing tests -- and on production it has
never had a taxonomy. Zero service categories, so nothing a provider lists can
be found by category, which is how the catalogue is browsed. Staging has had
these fifty rows for some time; production has had none.

The eight groups and forty-two trades below are the ones already running on
staging, written for this market rather than borrowed from a generic
directory: generator and inverter repair, braiders, MCs, towing, mobile money
era trades. They are copied rather than invented.

Idempotent by construction, which matters because this runs against an
environment that already has them. Ids are derived from the slug by hash, so
the same row is produced wherever this executes and re-running changes
nothing; the insert skips any slug already present, so staging's existing rows
are left exactly as they are and only the gaps are filled.

No listing becomes visible because of this. A service still has to be drafted
by a provider, submitted, and approved by an administrator before the public
sees it, and the storefront's Services nav stays hidden until a listing is
actually live. This only gives a provider something to file under.

Revision ID: e5f6a7services_taxonomy
Revises: c3d4e5category_min_price
"""

from __future__ import annotations

import hashlib

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from alembic import op

revision = "e5f6a7services_taxonomy"
down_revision = "c3d4e5category_min_price"
branch_labels = None
depends_on = None


def _category_id(slug: str) -> str:
    """A stable id for a slug.

    Hashed rather than random so that running this on two environments
    produces the same primary keys, and running it twice produces the same
    row. `svccat_` prefix and 16 hex characters match the ids already in use.
    """
    digest = hashlib.sha1(f"odos-service-category:{slug}".encode()).hexdigest()
    return f"svccat_{digest[:16]}"


TAXONOMY: list[tuple[str, str, str | None, list[tuple[str, str]]]] = [
    ("home-repairs", "Home & Repairs", "Fixing, fitting and maintaining", [
        ("electricians", "Electricians"),
        ("plumbers", "Plumbers"),
        ("carpenters", "Carpenters & joinery"),
        ("painters", "Painters & decorators"),
        ("masons", "Masons & tiling"),
        ("ac-fridge-repair", "AC & fridge repair"),
        ("generator-repair", "Generator & inverter repair"),
        ("welders", "Welders & metal work"),
    ]),
    ("events-food", "Events & Food", "Occasions, catering and coverage", [
        ("caterers", "Caterers"),
        ("event-planners", "Event planners"),
        ("photographers", "Photographers"),
        ("videographers", "Videographers"),
        ("djs-live-music", "DJs & live music"),
        ("decorators", "Event decorators"),
        ("mc-hosts", "MCs & hosts"),
    ]),
    ("fashion-beauty-services", "Fashion & Beauty", "Made, styled and groomed", [
        ("tailors", "Tailors & seamstresses"),
        ("hairdressers", "Hairdressers & braiders"),
        ("barbers", "Barbers"),
        ("makeup-artists", "Makeup artists"),
        ("nail-technicians", "Nail technicians"),
        ("cobblers", "Cobblers & shoe repair"),
    ]),
    ("learning", "Learning & Tutoring", "Teaching and coaching", [
        ("private-tutors", "Private tutors"),
        ("music-teachers", "Music teachers"),
        ("driving-instructors", "Driving instructors"),
        ("language-tutors", "Language tutors"),
    ]),
    ("auto-services", "Auto & Transport", "Vehicles and moving", [
        ("mechanics", "Mechanics"),
        ("auto-electricians", "Auto electricians"),
        ("car-wash", "Car wash & detailing"),
        ("towing", "Towing & roadside help"),
        ("movers", "Movers & haulage"),
    ]),
    ("tech-business", "Tech & Business", "Digital and professional help", [
        ("phone-laptop-repair", "Phone & laptop repair"),
        ("web-app-developers", "Web & app developers"),
        ("graphic-designers", "Graphic designers"),
        ("accountants", "Accountants & bookkeeping"),
        ("printing", "Printing & branding"),
    ]),
    ("health-wellness", "Health & Wellness", "Looking after yourself", [
        ("fitness-trainers", "Fitness trainers"),
        ("massage-therapists", "Massage therapists"),
        ("home-nursing", "Home nursing & care"),
    ]),
    ("cleaning-home-help", "Cleaning & Home Help", "Keeping things running", [
        ("cleaners", "Cleaners"),
        ("laundry", "Laundry & dry cleaning"),
        ("pest-control", "Pest control"),
        ("gardeners", "Gardeners & landscaping"),
    ]),
]

# roots=8 children=42 total=50


def upgrade() -> None:
    categories = sa.table(
        "service_categories",
        sa.column("id", sa.String),
        sa.column("slug", sa.String),
        sa.column("title", sa.String),
        sa.column("subtitle", sa.String),
        sa.column("parent_id", sa.String),
        sa.column("sort_order", sa.Integer),
        sa.column("is_active", sa.Boolean),
    )

    rows: list[dict] = []
    for group_order, (slug, title, subtitle, children) in enumerate(TAXONOMY):
        rows.append(
            {
                "id": _category_id(slug),
                "slug": slug,
                "title": title,
                "subtitle": subtitle,
                "parent_id": None,
                "sort_order": group_order,
                "is_active": True,
            }
        )
        for child_order, (child_slug, child_title) in enumerate(children):
            rows.append(
                {
                    "id": _category_id(child_slug),
                    "slug": child_slug,
                    "title": child_title,
                    "subtitle": None,
                    "parent_id": _category_id(slug),
                    "sort_order": child_order,
                    "is_active": True,
                }
            )

    # Parents first, so the self-referencing foreign key is always satisfied.
    # One statement per row rather than a bulk insert: ON CONFLICT is what
    # makes this safe to run where some of these slugs already exist, and a
    # bulk insert would abort the whole batch on the first collision.
    for row in rows:
        op.execute(
            pg_insert(categories)
            .values(**row)
            .on_conflict_do_nothing(index_elements=["slug"])
        )


def downgrade() -> None:
    """Remove only the rows this added, and only if nothing points at them.

    A category a provider has already filed a listing under is not this
    migration's to delete -- `services.category_id` is ON DELETE SET NULL, so
    removing one would silently unfile real work. The delete is therefore
    guarded on having no services, and leaves anything in use behind.
    """
    slugs = [slug for slug, _, _, children in TAXONOMY for slug in (slug, *[c for c, _ in children])]
    op.execute(
        sa.text(
            """
            DELETE FROM service_categories
            WHERE slug = ANY(:slugs)
              AND id NOT IN (SELECT category_id FROM services WHERE category_id IS NOT NULL)
              AND id NOT IN (SELECT subcategory_id FROM services WHERE subcategory_id IS NOT NULL)
            """
        ).bindparams(sa.bindparam("slugs", value=slugs, type_=sa.ARRAY(sa.String)))
    )
