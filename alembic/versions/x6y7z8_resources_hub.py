"""Resources hub: the website's explore-and-learn library, built on guided videos.

Revision ID: x6y7z8resourceshub
Revises: w5x6y7providerprojects

Additive only. Nine new tables, two new admin permissions, and seed content.

Schema
------
`resources` (with a stored, weighted tsvector for search), its categories,
homepage sections, and the engagement tables (bookmarks, feedback, daily
views, video plays, zero-result searches, topic suggestions). A video
resource may point at `guide_videos` so the app and the website share one
asset; ON DELETE SET NULL keeps the resource if the guided video goes.

Permissions
-----------
`resources.view` and `resources.manage` are granted to every role, and every
per-person override, that holds the matching `guides.*` permission today —
Resources is the website face of the same content desk. Fresh databases get
the same result from `seed_default_roles`, whose role specs carry the new codes.

Seed
----
Idempotent by slug. Every written item describes a feature verified in the
web app's routes and components; its button points at a real route, with
`cta_requires` saying who can use it. Videos are seeded as drafts with no
asset — the content team attaches them. No stories, testimonials or numbers.
"""

from __future__ import annotations

import json
import re
import uuid

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "x6y7z8resourceshub"
down_revision = "w5x6y7providerprojects"
branch_labels = None
depends_on = None

SEARCH_VECTOR_SQL = (
    "setweight(to_tsvector('english'::regconfig, coalesce(title, '')), 'A') || "
    "setweight(to_tsvector('english'::regconfig, coalesce(summary, '') || ' ' || "
    "coalesce(search_keywords, '')), 'B') || "
    "setweight(to_tsvector('english'::regconfig, coalesce(body_text, '')), 'C')"
)

#: guides permission -> the resources permission granted alongside it.
GRANTED_ALONGSIDE_GUIDES = {
    "guides.view": "resources.view",
    "guides.manage": "resources.manage",
}

NEW_PERMISSIONS = [
    (
        "resources.view", "resources", "view", "View resources",
        "Browse Resources content, suggestions and engagement analytics.",
    ),
    (
        "resources.manage", "resources", "manage", "Manage resources",
        "Create, edit, publish, archive and arrange Resources guides, videos and categories.",
    ),
]


def granted_alongside_guides(codes: set[str]) -> set[str]:
    """What a role holding `codes` holds after this migration. Shared with the
    role-design test so the seed and migrated databases stay comparable."""
    return set(codes) | {new for old, new in GRANTED_ALONGSIDE_GUIDES.items() if old in codes}


def _ts(column_name: str = "created_at") -> sa.Column:
    return sa.Column(column_name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    _create_schema()
    _grant_permissions()
    _seed()


def _create_schema() -> None:
    op.create_table(
        "resource_categories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.String(80), nullable=False, unique=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.String(400), nullable=True),
        sa.Column("icon", sa.String(60), nullable=True),
        sa.Column("audience", sa.String(30), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        _ts(),
        _ts("updated_at"),
    )

    op.create_table(
        "resources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("slug", sa.String(120), nullable=False, unique=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.String(400), nullable=False, server_default=""),
        sa.Column("body", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("body_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("search_keywords", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(SEARCH_VECTOR_SQL, persisted=True),
            nullable=True,
        ),
        sa.Column("cover_image_url", sa.String(600), nullable=True),
        sa.Column(
            "category_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("resource_categories.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("tags", postgresql.ARRAY(sa.String(40)), nullable=False, server_default="{}"),
        sa.Column(
            "audiences", postgresql.ARRAY(sa.String(30)), nullable=False, server_default="{everyone}"
        ),
        sa.Column("is_featured", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_members_only", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reading_minutes", sa.Integer(), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column(
            "guide_video_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("guide_videos.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("video_provider", sa.String(20), nullable=True),
        sa.Column("video_url", sa.String(600), nullable=True),
        sa.Column("video_embed_url", sa.String(600), nullable=True),
        sa.Column("video_thumbnail_url", sa.String(600), nullable=True),
        sa.Column("video_public_id", sa.String(300), nullable=True),
        sa.Column("video_width", sa.Integer(), nullable=True),
        sa.Column("video_height", sa.Integer(), nullable=True),
        sa.Column("feature_key", sa.String(60), nullable=True),
        sa.Column("cta_label", sa.String(60), nullable=True),
        sa.Column("cta_href", sa.String(500), nullable=True),
        sa.Column("cta_requires", sa.String(30), nullable=False, server_default="none"),
        sa.Column(
            "related_ids", postgresql.ARRAY(postgresql.UUID(as_uuid=True)), nullable=False,
            server_default="{}",
        ),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        _ts(),
        _ts("updated_at"),
        sa.CheckConstraint(
            "kind IN ('video', 'guide', 'spotlight', 'tip', 'update', 'story', 'faq')",
            name="ck_resources_kind",
        ),
        sa.CheckConstraint("status IN ('draft', 'published', 'archived')", name="ck_resources_status"),
        sa.CheckConstraint(
            "cta_requires IN ('none', 'signed_in', 'vendor', 'product_vendor', 'service_provider')",
            name="ck_resources_cta_requires",
        ),
        sa.CheckConstraint(
            "video_provider IS NULL OR video_provider IN ('cloudinary', 'youtube', 'vimeo', 'file')",
            name="ck_resources_video_provider",
        ),
    )
    op.create_index("ix_resources_category_id", "resources", ["category_id"])
    op.create_index("ix_resources_guide_video_id", "resources", ["guide_video_id"])
    op.create_index("ix_resources_feature_key", "resources", ["feature_key"])
    op.create_index("ix_resources_status_published_at", "resources", ["status", "published_at"])
    op.create_index("ix_resources_tags", "resources", ["tags"], postgresql_using="gin")
    op.create_index("ix_resources_audiences", "resources", ["audiences"], postgresql_using="gin")
    op.create_index("ix_resources_search_vector", "resources", ["search_vector"], postgresql_using="gin")

    op.create_table(
        "resource_sections",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("subtitle", sa.String(240), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        _ts(),
        _ts("updated_at"),
        sa.CheckConstraint(
            "kind IN ('featured', 'collection', 'latest', 'popular', 'for_you', 'category', 'kind')",
            name="ck_resource_sections_kind",
        ),
    )

    op.create_table(
        "resource_bookmarks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("resources.id", ondelete="CASCADE"), nullable=False),
        _ts(),
        sa.UniqueConstraint("user_id", "resource_id", name="uq_resource_bookmarks_user_resource"),
    )
    op.create_index("ix_resource_bookmarks_resource_id", "resource_bookmarks", ["resource_id"])

    op.create_table(
        "resource_feedback",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("resources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("voter_key", sa.String(64), nullable=False),
        sa.Column("helpful", sa.Boolean(), nullable=False),
        _ts(),
        _ts("updated_at"),
        sa.UniqueConstraint("resource_id", "voter_key", name="uq_resource_feedback_voter"),
    )

    op.create_table(
        "resource_views",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("resources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("viewer_key", sa.String(64), nullable=False),
        sa.Column("viewer_audience", sa.String(30), nullable=False),
        sa.Column("view_date", sa.Date(), nullable=False),
        _ts(),
        _ts("last_viewed_at"),
        sa.UniqueConstraint("resource_id", "viewer_key", "view_date", name="uq_resource_views_daily"),
    )
    op.create_index("ix_resource_views_view_date", "resource_views", ["view_date"])
    op.create_index("ix_resource_views_user_recent", "resource_views", ["user_id", "last_viewed_at"])
    op.create_index("ix_resource_views_resource_date", "resource_views", ["resource_id", "view_date"])

    op.create_table(
        "resource_play_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("resources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("viewer_key", sa.String(64), nullable=False),
        sa.Column("event", sa.String(10), nullable=False),
        sa.Column("event_date", sa.Date(), nullable=False),
        _ts(),
        sa.CheckConstraint("event IN ('play', 'complete')", name="ck_resource_play_events_event"),
        sa.UniqueConstraint(
            "resource_id", "viewer_key", "event", "event_date", name="uq_resource_play_events_daily"
        ),
    )
    op.create_index("ix_resource_play_events_date", "resource_play_events", ["event_date"])

    op.create_table(
        "resource_search_misses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("term", sa.String(80), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.UniqueConstraint("term", "day", name="uq_resource_search_misses_term_day"),
    )
    op.create_index("ix_resource_search_misses_day", "resource_search_misses", ["day"])

    op.create_table(
        "resource_suggestions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("topic", sa.String(200), nullable=False),
        sa.Column("details", sa.String(1000), nullable=True),
        sa.Column("audience", sa.String(30), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        _ts(),
        _ts("updated_at"),
        sa.CheckConstraint(
            "status IN ('new', 'planned', 'done', 'dismissed')", name="ck_resource_suggestions_status"
        ),
    )
    op.create_index(
        "ix_resource_suggestions_status_created", "resource_suggestions", ["status", "created_at"]
    )


def _grant_permissions() -> None:
    bind = op.get_bind()
    known = bind.execute(text("SELECT count(*) FROM admin_permissions")).scalar() or 0
    # A database whose catalogue is empty has never run the application; the
    # startup seed creates everything, from role specs that already carry the
    # new codes. Same reasoning as f8g9h0_realign_admin_roles.
    if not known:
        return

    for code, module, action, label, description in NEW_PERMISSIONS:
        bind.execute(
            text(
                "INSERT INTO admin_permissions (code, module, action, label, description, "
                "is_sensitive, is_retired) VALUES (:code, :module, :action, :label, :description, "
                "false, false) ON CONFLICT (code) DO NOTHING"
            ),
            {"code": code, "module": module, "action": action, "label": label, "description": description},
        )

    for old, new in GRANTED_ALONGSIDE_GUIDES.items():
        params = {"old": old, "new": new, "reason": f"Mirrors {old} (Resources hub migration)"}
        bind.execute(
            text(
                "INSERT INTO admin_role_permissions (id, role_id, permission_code) "
                "SELECT gen_random_uuid(), rp.role_id, CAST(:new AS VARCHAR) "
                "FROM admin_role_permissions rp "
                "WHERE rp.permission_code = CAST(:old AS VARCHAR) AND NOT EXISTS ("
                "  SELECT 1 FROM admin_role_permissions x "
                "  WHERE x.role_id = rp.role_id AND x.permission_code = CAST(:new AS VARCHAR))"
            ),
            params,
        )
        bind.execute(
            text(
                "INSERT INTO admin_permission_overrides "
                "(id, user_id, permission_code, effect, reason, created_by, created_at) "
                "SELECT gen_random_uuid(), o.user_id, CAST(:new AS VARCHAR), o.effect, "
                "CAST(:reason AS VARCHAR), o.created_by, now() "
                "FROM admin_permission_overrides o "
                "WHERE o.permission_code = CAST(:old AS VARCHAR) AND NOT EXISTS ("
                "  SELECT 1 FROM admin_permission_overrides x "
                "  WHERE x.user_id = o.user_id AND x.permission_code = CAST(:new AS VARCHAR))"
            ),
            params,
        )


# ---------------------------------------------------------------------------
# Seed content
# ---------------------------------------------------------------------------


def P(text_: str) -> dict:
    return {"type": "paragraph", "text": text_}


def H(text_: str) -> dict:
    return {"type": "heading", "text": text_}


def TIP(text_: str) -> dict:
    return {"type": "tip", "text": text_}


def LIST(*items: str) -> dict:
    return {"type": "list", "items": list(items)}


def STEPS(*items: tuple[str, str]) -> dict:
    return {"type": "steps", "items": [{"title": t, "text": b} for t, b in items]}


def QA(*items: tuple[str, str]) -> dict:
    return {"type": "qa", "items": [{"q": q, "a": a} for q, a in items]}


CATEGORIES = [
    ("discover-odos", "Discover Odos", "What Odos is, how it works and where to start.", "compass", "everyone"),
    ("shop-smarter", "Shop smarter", "Save money, find great sellers and keep track of every order.", "shopping-bag", "shoppers"),
    ("grow-your-store", "Grow your store", "Sell more with the tools in your Seller Center.", "store", "product_vendors"),
    ("build-your-service-business", "Build your service business", "List your services, take bookings and show off your work.", "briefcase", "service_providers"),
    ("make-more-of-odos", "Make more of Odos", "Handy features that are easy to miss.", "sparkles", "everyone"),
    ("whats-new", "What's new", "New features and changes on Odos.", "megaphone", "everyone"),
]


def R(slug, kind, category, title, summary, *, audiences=("everyone",), tags=(), feature=None,
      cta=None, featured=False, body=(), status="published"):
    return {
        "slug": slug, "kind": kind, "category": category, "title": title, "summary": summary,
        "audiences": list(audiences), "tags": list(tags), "feature_key": feature,
        "cta": cta, "featured": featured, "body": list(body), "status": status,
    }


RESOURCES = [
    # --- Discover Odos ----------------------------------------------------
    R(
        "getting-started-on-odos", "guide", "discover-odos",
        "Getting started on Odos",
        "Odos brings many stores and local service providers into one place. Here's how to find what you need and get it delivered.",
        tags=("getting started", "shopping", "basics"), feature="marketplace", featured=True,
        cta=("Start exploring", "/products", "none"),
        body=[
            P("Odos is a marketplace: lots of independent stores sell products here, and local providers offer services you can book. You can browse everything without an account and sign in when you're ready to check out."),
            STEPS(
                ("Browse or search", "Use the search bar for products, services and stores, or open [All products](/products), [Categories](/categories) and [Stores](/stores)."),
                ("Save what you like", "Tap the heart on a product to keep it in your [saved items](/wishlist), or press **Save store** on a store you want to come back to."),
                ("Fill one cart from many stores", "Add items from any store. Your cart groups them by vendor, and you check out once."),
                ("Track each package", "Every vendor delivers separately, so each package gets its own status in [Orders](/orders)."),
            ),
            TIP("Your cart works before you sign in. You'll be asked to log in at checkout so we can place the order and keep you updated."),
        ],
    ),
    R(
        "start-selling-on-odos", "guide", "discover-odos",
        "How to start selling or offering services on Odos",
        "Applying is free. Tell us about your business, verify who you are, and once approved your Seller Center opens on the same account.",
        tags=("selling", "vendor application", "become a vendor"), feature="vendor-application", featured=True,
        cta=("Apply to sell", "/account?tab=vendor&apply=1", "signed_in"),
        body=[
            P("Anyone with an Odos account can apply to sell products, offer services, or both. There's no monthly fee; Odos takes a commission on what you sell. Read [how selling works](/sell) for the details."),
            STEPS(
                ("Open Become a Vendor", "Sign in, go to your account and open the **Become a Vendor** tab."),
                ("Choose what you'll do", "Pick **Sell products**, **Offer services** or **Both**. One store can do both."),
                ("Describe your business", "Add your business name, category, a short description and a phone number, then set up your public store profile."),
                ("Verify", "Your Ghana Card number is required. A business registration number and certificate are optional but help you earn a verified badge."),
                ("Add location and visuals", "Add your location, and a logo and banner so shoppers recognise you."),
                ("Submit", "Press **Submit vendor application**. A checklist shows anything still missing."),
            ),
            P("You can follow your application in the same tab. If Odos asks for changes, press **Apply again** — your answers are kept. Once you're approved, the Seller Center opens on your existing account; there's no second login."),
        ],
    ),
    R(
        "selling-on-odos-faq", "faq", "discover-odos",
        "Selling on Odos: common questions",
        "Costs, what you can sell, and where your money goes.",
        tags=("selling", "fees", "payouts"), feature="vendor-application",
        cta=("How selling works", "/sell", "none"),
        body=[
            QA(
                ("Does it cost anything to apply?", "No. Applying is free and there's no monthly fee. Odos takes a commission on sales."),
                ("Can I sell products and offer services?", "Yes. Choose **Both** when you apply. It's one store and one Seller Center, and the menu shows the tools for each."),
                ("I already sell products. Can I add services later?", "Yes. In the Seller Center, open **Service listings** and press **Switch services on**. A short provider application may follow."),
                ("Where does my money go?", "Earnings go to your Odos wallet, which you'll find under **Earnings** in the Seller Center. From there you can request a withdrawal to mobile money or a bank account."),
                ("How are service bookings paid?", "When a provider asks for payment upfront, the customer pays when booking and Odos holds the money until the customer confirms the work is done."),
            ),
        ],
    ),
    # --- Shop smarter -------------------------------------------------------
    R(
        "how-checkout-works", "guide", "shop-smarter",
        "How checkout works",
        "Three short steps — delivery address, delivery speed and payment — even when your cart has items from several stores.",
        audiences=("shoppers",), tags=("checkout", "payment", "delivery"), feature="checkout",
        cta=("Go to your cart", "/cart", "none"),
        body=[
            STEPS(
                ("Delivery address", "Pick a saved address or choose **Deliver somewhere else**. Add delivery notes if the rider needs directions."),
                ("Delivery speed", "Choose a speed for each vendor's package. If a cut-off has passed, we'll tell you it will arrive the next day."),
                ("Payment", "Pay with your Odos wallet, mobile money or card."),
            ),
            TIP("Have a voucher? Enter the code at checkout and press **Apply**, or pick one from **Your Voucher Wallet**."),
            P("After paying, your order appears in [Orders](/orders) with a separate status for each vendor's package."),
        ],
    ),
    R(
        "track-your-orders", "guide", "shop-smarter",
        "Track your orders, package by package",
        "Each vendor delivers separately. Here's how to follow every package and what to do if something's not right.",
        audiences=("shoppers",), tags=("orders", "delivery", "tracking"), feature="orders", featured=True,
        cta=("View your orders", "/orders", "signed_in"),
        body=[
            P("Open [Orders](/orders) to see everything you've bought. Use the tabs to switch between **In progress** and **Delivered**."),
            H("Inside an order"),
            LIST(
                "Each vendor's package has its own status timeline.",
                "When a package arrives, press **I've received this package** — then you can review the item.",
                "If something's wrong, use **Report problem** or **Request reschedule** on the delivery.",
                "Need to cancel? Use **Cancel order**, or **Request cancellation** once the seller has to approve it.",
            ),
            TIP("Every order has a receipt you can open from the order page."),
        ],
    ),
    R(
        "using-vouchers", "guide", "shop-smarter",
        "Using vouchers: redeem, save and apply",
        "Collect vouchers in your wallet and use them at checkout.",
        audiences=("shoppers",), tags=("vouchers", "discounts", "savings"), feature="vouchers",
        cta=("Open your vouchers", "/account?tab=vouchers", "signed_in"),
        body=[
            STEPS(
                ("Redeem a code", "In your account, open **Vouchers**, enter the code and press **Redeem**. It's added to your voucher wallet."),
                ("Save offers from stores", "Some stores show a voucher on their page. Press **Save offer** to keep it in your wallet."),
                ("Apply at checkout", "Enter the code and press **Apply**, or choose a voucher from **Your Voucher Wallet**."),
            ),
            TIP("Check each voucher's minimum spend and end date in your wallet — they're shown on every voucher."),
        ],
    ),
    R(
        "make-an-offer", "spotlight", "shop-smarter",
        "Make an offer on negotiable products",
        "Some sellers accept offers. Propose your price — if the seller agrees, you check out at that price.",
        audiences=("shoppers",), tags=("offers", "negotiation", "price"), feature="negotiations",
        cta=("See your offers", "/account/negotiations", "signed_in"),
        body=[
            P("When a product page says **This seller accepts offers**, you can propose your own price per unit."),
            STEPS(
                ("Send an offer", "Press **Make an offer**, enter your price per unit and the quantity, add a message if you like, and press **Send offer**."),
                ("Wait for the reply", "The seller can accept, decline or counter. You can accept or decline a counter, or withdraw your offer."),
                ("Check out at the agreed price", "Once you agree, the price is reserved for you only. Use it before the countdown runs out."),
            ),
            P("Follow all your offers on [My negotiations](/account/negotiations)."),
        ],
    ),
    R(
        "save-stores-you-love", "tip", "shop-smarter",
        "Save stores and items you love",
        "Keep your favourite stores one tap away and watch the prices of items you've saved.",
        audiences=("shoppers",), tags=("saved stores", "wishlist", "favourites"), feature="saved-stores",
        cta=("Your saved stores", "/account/saved-stores", "signed_in"),
        body=[
            LIST(
                "Press **Save store** on any store page to add it to your [saved stores](/account/saved-stores).",
                "Tap the heart on a product to add it to your [saved items](/wishlist).",
                "Saved items show when a price has dropped or gone up since you saved it, and when something is out of stock.",
            ),
            TIP("Saved items stay in this browser until you sign in. Sign in to keep them on your account and see them in the phone app too."),
        ],
    ),
    R(
        "campaigns-and-flash-sales", "spotlight", "shop-smarter",
        "Never miss a deal: campaigns and flash sales",
        "Seasonal campaigns and time-limited flash deals, all in one place.",
        audiences=("shoppers",), tags=("deals", "campaigns", "flash sales"), feature="campaigns",
        cta=("Browse deals", "/deals", "none"),
        body=[
            LIST(
                "[Campaigns](/campaigns) are seasonal events with products from many vendors. Every product is reviewed before it appears.",
                "[Deals](/deals) shows store deals and upcoming flash events with a countdown.",
                "Press **Notify me** on an upcoming flash event and we'll remind you when it starts (you'll need to be signed in).",
            ),
        ],
    ),
    R(
        "book-a-service", "guide", "shop-smarter",
        "Book a service on Odos",
        "Find a provider, book a time or ask for a quote, and pay safely — Odos holds the payment until you confirm the work is done.",
        audiences=("shoppers",), tags=("services", "bookings", "quotes"), feature="services",
        cta=("Find a service", "/services", "none"),
        body=[
            STEPS(
                ("Find a provider", "Search [Services](/services) by the work you need and where. Each listing shows reviews, packages and past work."),
                ("Book or ask for a quote", "**Book now** lets you choose a package and a time. **Request a quote** lets you describe the job and add photos; the provider replies with a price."),
                ("Pay safely", "If the provider asks for payment upfront, Odos holds it until you confirm the work is done."),
                ("Confirm and review", "When the work is marked complete, press **Confirm and release**. If you don't, payment releases automatically 48 hours later."),
            ),
            TIP("Not sure yet? Use **Message the provider** to ask questions before you book."),
            P("Your bookings and quotes live in your account under **Bookings** and **Quotes**."),
        ],
    ),
    R(
        "returns-and-refunds-faq", "faq", "shop-smarter",
        "Returns and refunds, answered",
        "How to ask for a refund, exchange or return, and where to read the policy.",
        audiences=("shoppers",), tags=("returns", "refunds"), feature="returns",
        cta=("Request a return", "/account?tab=returns", "signed_in"),
        body=[
            QA(
                ("How do I request a return?", "In your account, open **Returns**. Delivered items are listed there. Choose refund, exchange or return, give a reason, and add up to 3 photos if they help."),
                ("Where can I see my request?", "In the same **Returns** tab — each request shows its status."),
                ("Where is the returns policy?", "Read [Returns, refunds and delivery](/returns)."),
                ("What happens if I cancel a booking?", "Refunds for cancelled service bookings go to your Odos wallet, following the provider's cancellation terms shown when you booked."),
            ),
        ],
    ),
    # --- Make more of Odos ------------------------------------------------
    R(
        "rewards-and-wallet", "spotlight", "make-more-of-odos",
        "Rewards and your Odos wallet",
        "Earn points as you shop, turn them into wallet money, and pay from your wallet at checkout.",
        audiences=("shoppers",), tags=("loyalty", "rewards", "wallet"), feature="loyalty",
        cta=("See your rewards", "/account?tab=loyalty", "signed_in"),
        body=[
            LIST(
                "Your account's **Rewards** tab shows your tier — Bronze, Silver, Gold or Platinum — and how close you are to the next one.",
                "100 points are worth GH₵1. Press **Redeem** to add their value to your Odos wallet.",
                "Top up your wallet from the **Wallet** tab, and choose it as your payment method at checkout.",
            ),
        ],
    ),
    R(
        "ask-the-odos-assistant", "tip", "make-more-of-odos",
        "Ask the Odos Assistant",
        "Describe what you're after and the assistant finds products, compares prices and points you to stores.",
        tags=("assistant", "search"), feature="assistant",
        cta=("Try the assistant", "/assistant", "none"),
        body=[
            P("Not sure what to search for? Open the [Odos Assistant](/assistant) and describe what you need in your own words. It can find products, compare prices and suggest stores to look at."),
        ],
    ),
    R(
        "chat-with-stores", "tip", "make-more-of-odos",
        "Ask a store before you buy",
        "Questions about size, stock or delivery? Message the store directly.",
        audiences=("shoppers",), tags=("chat", "messages", "stores"), feature="chat",
        cta=("Browse stores", "/stores", "none"),
        body=[
            LIST(
                "Press **Chat Store** on a product page, or **Chat** on a store page.",
                "For services, use **Message the provider** on the listing.",
                "Your conversations are kept in your account under **Chats**.",
            ),
            TIP("Need Odos itself? Use **Message ODOS** on the [Help](/help) page."),
        ],
    ),
    # --- Grow your store ----------------------------------------------------
    R(
        "seller-center-tour", "guide", "grow-your-store",
        "Your Seller Center at a glance",
        "Where to find orders, earnings, your store profile and the tools to grow — all in one place.",
        audiences=("product_vendors", "service_providers"), tags=("seller center", "dashboard"),
        feature="seller-center", featured=True,
        cta=("Open Seller Center", "/seller", "vendor"),
        body=[
            P("The Seller Center opens once your application is approved. Its menu only shows the tools that fit your business — product tools if you sell products, booking tools if you offer services."),
            LIST(
                "**Dashboard** — earnings, what needs your attention, and listing health for the last 7, 30 or 90 days.",
                "**Orders** — confirm, prepare and dispatch orders, and request an Odos rider.",
                "**Earnings** — what's ready to withdraw, what's on hold, and your payout account.",
                "**Store profile** — your name, description, contact details, opening hours, logo and banner.",
                "**Messages** and **Reviews** — talk to customers and reply to reviews.",
            ),
            TIP("Going away? Set an availability or vacation message in **Store profile** so customers know when you're back."),
        ],
    ),
    R(
        "add-your-first-product", "guide", "grow-your-store",
        "Add products that sell",
        "Good photos, clear options and the right stock level — here's how to add a product and what happens next.",
        audiences=("product_vendors",), tags=("products", "listing", "photos"), feature="products",
        cta=("Add a product", "/seller/products/new", "product_vendor"),
        body=[
            STEPS(
                ("Basics", "Give the product a clear name and description, and choose its category."),
                ("Photos", "Add bright, sharp photos that show the product clearly."),
                ("Variations", "Add colours, sizes or specifications if the product comes in options."),
                ("Price and stock", "Set your price, an optional compare-at price, and how many you have."),
                ("Submit", "Press **Add product**. It shows **Under review** until Odos approves it."),
            ),
            TIP("Editing a live product sends it back for review, so double-check before you save."),
        ],
    ),
    R(
        "storefront-sections", "spotlight", "grow-your-store",
        "Organise your storefront with sections",
        "Group products into rows like \"New arrivals\" so shoppers find things faster on your store page.",
        audiences=("product_vendors",), tags=("storefront", "sections", "merchandising"), feature="product-sections",
        cta=("Arrange your storefront", "/seller/sections", "product_vendor"),
        body=[
            LIST(
                "In **Storefront**, add a section by name — for example \"New arrivals\" or \"Gift ideas\".",
                "Open a section to add a description, a cover image and the products it shows. A product can sit in several sections.",
                "Reorder sections with the arrows, rename them, or hide one without deleting it.",
                "Deleting a section never deletes products — they stay in your catalogue.",
            ),
        ],
    ),
    R(
        "create-store-vouchers", "guide", "grow-your-store",
        "Create vouchers for your store",
        "Reward customers with discount codes. Choose who can use them, set limits, and Odos reviews each one before it goes live.",
        audiences=("product_vendors",), tags=("vouchers", "discounts", "marketing"), feature="vouchers",
        cta=("Create a voucher", "/seller/vouchers", "product_vendor"),
        body=[
            H("Three kinds of voucher"),
            LIST(
                "**Automatic** — applies for eligible shoppers without claiming first.",
                "**Claimable** — shoppers save it from your store page into their wallet.",
                "**Gifted** — only shoppers you send it to can use it.",
            ),
            STEPS(
                ("Set it up", "Choose a code and title, a percent or amount off, and optional limits: minimum order, maximum discount, expiry, total uses and uses per shopper."),
                ("Submit for review", "Press **Create voucher**. It shows **Awaiting ODOS review** until it's approved."),
                ("Manage it", "Pause and resume it, gift it to a shopper by email, or archive it when you're done."),
            ),
        ],
    ),
    R(
        "campaigns-for-sellers", "guide", "grow-your-store",
        "Join campaigns and flash sales",
        "Put your products in front of more shoppers during Odos events.",
        audiences=("product_vendors",), tags=("campaigns", "flash sales", "marketing"), feature="campaigns",
        cta=("See open campaigns", "/seller/campaigns", "product_vendor"),
        body=[
            H("Campaigns"),
            P("Odos runs seasonal campaigns and invites vendors to take part. Open **Campaigns**, choose one, and press **Submit products**. Each campaign shows its dates and any price or minimum discount it requires. Every entry is reviewed before it goes live."),
            H("Flash sales"),
            P("In **Flash sales**, choose a product, an upcoming event (or any event) and your flash price, then press **Submit nomination**. Your nominations and their review status are listed below."),
        ],
    ),
    R(
        "accept-offers-from-shoppers", "spotlight", "grow-your-store",
        "Let shoppers make offers",
        "Turn on offers for a product and agree prices directly with interested shoppers.",
        audiences=("product_vendors",), tags=("offers", "negotiation", "pricing"), feature="negotiations",
        cta=("Review offers", "/seller/negotiations", "product_vendor"),
        body=[
            STEPS(
                ("Turn it on", "In the product form, tick **Shoppers can make me an offer on this product**."),
                ("Set your limits", "Add the lowest price you'd accept (private — shoppers never see it), the most units per agreement, and an optional note shown beside the offer button."),
                ("Reply to offers", "Open **Negotiations** in the Seller Center to accept, decline or counter."),
            ),
        ],
    ),
    R(
        "get-paid", "guide", "grow-your-store",
        "Get paid: earnings and withdrawals",
        "How your earnings become money in your mobile money or bank account.",
        audiences=("product_vendors", "service_providers"), tags=("earnings", "payouts", "wallet"), feature="earnings",
        cta=("Open Earnings", "/seller/wallet", "vendor"),
        body=[
            STEPS(
                ("Add a payout account", "In **Earnings**, add mobile money or a bank account: provider, account name and number."),
                ("Check what's ready", "Earnings shows what's ready to withdraw, what's still on hold and your lifetime earnings."),
                ("Request a withdrawal", "Enter an amount (the minimum is shown on the page) and press **Request withdrawal**. Odos reviews each request."),
            ),
            TIP("Money from service bookings is held until the customer confirms the work is done, or releases automatically 48 hours after you mark it complete."),
        ],
    ),
    # --- Build your service business ---------------------------------------
    R(
        "set-up-service-listings", "guide", "build-your-service-business",
        "Set up your service listings",
        "Decide how you price, how customers book and when they pay — then publish a listing that wins bookings.",
        audiences=("service_providers",), tags=("services", "listings", "pricing"), feature="services",
        cta=("Open service listings", "/seller/services", "service_provider"),
        body=[
            H("Choose how you price"),
            LIST(
                "A price per package, one fixed price, or \"from\" a starting price.",
                "By the hour.",
                "Quote after you see the job, or price on request.",
            ),
            H("Choose how customers book"),
            LIST(
                "**Customer requests, I accept** — you confirm each booking.",
                "**Customers book a slot instantly** — from your availability.",
            ),
            STEPS(
                ("Set payment and cancellation", "Ask for payment upfront (held by Odos until the work is done) or nothing at booking, and set your cancellation window and fee."),
                ("Add packages and extras", "Offer clear options with prices customers can compare."),
                ("Set your availability", "Save your weekly hours and close specific dates when you're away."),
                ("Submit", "New listings and edits are reviewed by Odos before they go live."),
            ),
        ],
    ),
    R(
        "add-services-to-your-store", "tip", "build-your-service-business",
        "Already selling products? Add services",
        "One store can sell products and offer services. Switch services on from your Seller Center.",
        audiences=("product_vendors", "hybrid_vendors"), tags=("services", "hybrid"), feature="services",
        cta=("Switch services on", "/seller/services", "vendor"),
        body=[
            P("Open **Service listings** in your Seller Center and press **Switch services on**. A short provider application may follow. Once services are on, your menu adds bookings, past work and team tools, and your store page shows both products and services."),
        ],
    ),
    R(
        "manage-bookings-and-quotes", "guide", "build-your-service-business",
        "Manage bookings and quotes",
        "Keep on top of requests, send quotes and get paid when the job is done.",
        audiences=("service_providers",), tags=("bookings", "quotes"), feature="bookings",
        cta=("Open bookings", "/seller/bookings", "service_provider"),
        body=[
            LIST(
                "**Bookings** has three tabs: Open, Closed and Enquiries.",
                "For a quote request, press **Send quote** with your price. The customer accepts it and picks a time.",
                "When the work is finished, mark it complete. The customer confirms, or payment releases automatically 48 hours later.",
            ),
            TIP("Have a team? Add team members in **Team** and assign them to bookings."),
        ],
    ),
    R(
        "show-your-past-work", "tip", "build-your-service-business",
        "Show your past work",
        "Projects with photos help customers trust you before they book.",
        audiences=("service_providers",), tags=("portfolio", "projects", "photos"), feature="projects",
        cta=("Add a project", "/seller/projects", "service_provider"),
        body=[
            P("In **Past work**, add a project with a title, a short story, where it was, when you finished and how long it took. Link it to a service and press **Save and add photos**. Projects appear in the gallery on your service page."),
            TIP("Before-and-after photos tell the story fastest."),
        ],
    ),
    # --- What's new -------------------------------------------------------
    R(
        "introducing-resources", "update", "whats-new",
        "Introducing Resources",
        "A new home for guides, videos and tips on getting more out of Odos — for shoppers, sellers and service providers.",
        tags=("resources", "new"), feature="resources", featured=True,
        body=[
            P("Resources brings together short guides, feature spotlights, tips and answers to common questions about Odos. Pick what describes you — shopping, selling products or offering services — and we'll put the most useful things first."),
            LIST(
                "Save anything to read later.",
                "Tell us whether a guide helped — it shapes what we improve.",
                "Can't find something? Suggest a topic and we'll consider writing it.",
            ),
        ],
    ),
]

# Videos: drafts with no asset. The content team attaches each video (upload,
# YouTube/Vimeo, or an existing guided video) and publishes it.
VIDEO_DRAFTS = [
    ("video-getting-around-odos", "discover-odos", "A quick tour of Odos", "Find products, stores and services, and see how one cart works across many stores.", ("everyone",)),
    ("video-apply-to-sell", "discover-odos", "How to apply to sell on Odos", "Walk through the vendor application from start to submit.", ("everyone",)),
    ("video-checkout-with-vouchers", "shop-smarter", "Checking out with a voucher", "Apply a voucher and choose delivery for each vendor's package.", ("shoppers",)),
    ("video-book-a-service", "shop-smarter", "How to book a service", "Book a time or request a quote, and confirm when the work is done.", ("shoppers",)),
    ("video-add-your-first-product", "grow-your-store", "How to add your first product", "Photos, options, price and stock — and what review means.", ("product_vendors",)),
    ("video-seller-center-tour", "grow-your-store", "A tour of the Seller Center", "Where everything lives once your store is approved.", ("product_vendors", "service_providers")),
    ("video-first-service-listing", "build-your-service-business", "Setting up your first service listing", "Pricing, booking type, payment and availability, step by step.", ("service_providers",)),
]

SECTIONS = [
    ("Featured", "Hand-picked to get you going.", "featured", {"limit": 6}),
    ("Start here for shoppers", "The essentials for buying on Odos.", "collection", {
        "resource_slugs": [
            "getting-started-on-odos", "how-checkout-works", "track-your-orders",
            "using-vouchers", "save-stores-you-love", "book-a-service",
        ],
    }),
    ("Grow your store", "Tools in your Seller Center that help you sell more.", "category", {"category_slug": "grow-your-store"}),
    ("Build your service business", "List services, take bookings and show your work.", "category", {"category_slug": "build-your-service-business"}),
    ("Latest", "New and recently updated.", "latest", {"limit": 8}),
    ("Popular", "What people are reading this month.", "popular", {"limit": 8}),
]

_MD_LINK = re.compile(r"\[([^\]\n]{0,200})\]\(([^)\n]*)\)")


def _plain(blocks: list[dict]) -> str:
    parts: list[str] = []
    for block in blocks:
        if block["type"] in {"paragraph", "heading", "tip"}:
            parts.append(block["text"])
        elif block["type"] == "list":
            parts.extend(block["items"])
        elif block["type"] == "steps":
            for item in block["items"]:
                parts.extend([item["title"], item["text"]])
        elif block["type"] == "qa":
            for item in block["items"]:
                parts.extend([item["q"], item["a"]])
    text_ = _MD_LINK.sub(lambda m: m.group(1), " ".join(parts))
    return re.sub(r"[*_]{1,2}", "", text_)


def _seed() -> None:
    bind = op.get_bind()

    category_ids: dict[str, str] = {}
    for position, (slug, title, description, icon, audience) in enumerate(CATEGORIES):
        bind.execute(
            text(
                "INSERT INTO resource_categories (id, slug, title, description, icon, audience, sort_order, is_active) "
                "VALUES (:id, :slug, :title, :description, :icon, :audience, :sort_order, true) "
                "ON CONFLICT (slug) DO NOTHING"
            ),
            {"id": str(uuid.uuid4()), "slug": slug, "title": title, "description": description,
             "icon": icon, "audience": audience, "sort_order": position},
        )
        category_ids[slug] = str(
            bind.execute(text("SELECT id FROM resource_categories WHERE slug = :slug"), {"slug": slug}).scalar()
        )

    insert_resource = text(
        "INSERT INTO resources (id, slug, kind, status, title, summary, body, body_text, search_keywords, "
        "category_id, tags, audiences, is_featured, published_at, reading_minutes, feature_key, "
        "cta_label, cta_href, cta_requires, sort_order) VALUES (:id, :slug, :kind, :status, :title, "
        ":summary, CAST(:body AS jsonb), :body_text, :search_keywords, :category_id, :tags, :audiences, "
        ":is_featured, CASE WHEN CAST(:publish_now AS boolean) THEN now() ELSE NULL END, :reading_minutes, "
        ":feature_key, :cta_label, :cta_href, :cta_requires, :sort_order) ON CONFLICT (slug) DO NOTHING"
    ).bindparams(
        sa.bindparam("tags", type_=postgresql.ARRAY(sa.String(40))),
        sa.bindparam("audiences", type_=postgresql.ARRAY(sa.String(30))),
    )

    for position, item in enumerate(RESOURCES):
        body_text = _plain(item["body"])
        words = len(f"{item['summary']} {body_text}".split())
        cta = item["cta"] or (None, None, "none")
        bind.execute(
            insert_resource,
            {
                "id": str(uuid.uuid4()), "slug": item["slug"], "kind": item["kind"],
                "status": item["status"], "title": item["title"], "summary": item["summary"],
                "body": json.dumps(item["body"]), "body_text": body_text,
                "search_keywords": " ".join([*item["tags"], item["feature_key"] or ""]).strip(),
                "category_id": category_ids[item["category"]], "tags": item["tags"],
                "audiences": item["audiences"], "is_featured": item["featured"],
                "reading_minutes": max(1, round(words / 200)), "feature_key": item["feature_key"],
                "cta_label": cta[0], "cta_href": cta[1], "cta_requires": cta[2],
                "sort_order": position, "publish_now": item["status"] == "published",
            },
        )

    for position, (slug, category, title, summary, audiences) in enumerate(VIDEO_DRAFTS):
        bind.execute(
            insert_resource,
            {
                "id": str(uuid.uuid4()), "slug": slug, "kind": "video", "status": "draft",
                "title": title, "summary": summary, "body": "[]", "body_text": "",
                "search_keywords": "video", "category_id": category_ids[category],
                "tags": ["video"], "audiences": list(audiences), "is_featured": False,
                "reading_minutes": None, "feature_key": None, "cta_label": None, "cta_href": None,
                "cta_requires": "none", "sort_order": 100 + position, "publish_now": False,
            },
        )

    existing_sections = bind.execute(text("SELECT count(*) FROM resource_sections")).scalar() or 0
    if existing_sections:
        return
    for position, (title, subtitle, kind, config) in enumerate(SECTIONS):
        resolved = {k: v for k, v in config.items() if k not in {"resource_slugs", "category_slug"}}
        if "resource_slugs" in config:
            rows = bind.execute(
                text("SELECT slug, id FROM resources WHERE slug = ANY(:slugs)").bindparams(
                    sa.bindparam("slugs", type_=postgresql.ARRAY(sa.String(120)))
                ),
                {"slugs": config["resource_slugs"]},
            ).all()
            ids = dict(rows)
            resolved["resource_ids"] = [str(ids[s]) for s in config["resource_slugs"] if s in ids]
        if "category_slug" in config:
            resolved["category_id"] = category_ids[config["category_slug"]]
        bind.execute(
            text(
                "INSERT INTO resource_sections (id, title, subtitle, kind, config, sort_order, is_enabled) "
                "VALUES (:id, :title, :subtitle, :kind, CAST(:config AS jsonb), :sort_order, true)"
            ),
            {"id": str(uuid.uuid4()), "title": title, "subtitle": subtitle, "kind": kind,
             "config": json.dumps(resolved), "sort_order": position},
        )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(text("DELETE FROM admin_permission_overrides WHERE permission_code LIKE 'resources.%'"))
    bind.execute(text("DELETE FROM admin_role_permissions WHERE permission_code LIKE 'resources.%'"))
    bind.execute(text("DELETE FROM admin_permissions WHERE code LIKE 'resources.%'"))
    op.drop_table("resource_suggestions")
    op.drop_table("resource_search_misses")
    op.drop_table("resource_play_events")
    op.drop_table("resource_views")
    op.drop_table("resource_feedback")
    op.drop_table("resource_bookmarks")
    op.drop_table("resource_sections")
    op.drop_table("resources")
    op.drop_table("resource_categories")
