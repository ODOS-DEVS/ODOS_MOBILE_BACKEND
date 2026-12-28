"""Seed a small, realistic services catalogue for local development.

A fresh local database has an empty Services section: two listings, one of them
a draft, and no images at all. You cannot design, review or test a discovery
experience against that — filters have nothing to filter, sorting has nothing
to order, and every card falls back to a coloured tile with the provider's
initials because `service_images` is empty.

This creates a handful of listings across several trades, from a few providers,
with real photographs uploaded through the same object-storage path the
application uses — so the URLs sit on the configured media host and pass the
image-host allowlist in `image_host_policy.py`, exactly as an uploaded photo
would.

LOCAL ONLY. `_refuse_unless_local()` aborts unless the database is the local
container, so this cannot be pointed at staging or production by accident or
by a stale `.env`. Nothing here is imported by application code.

Safe to re-run. Matches on slug, creates what is missing, and leaves existing
rows alone, so edits made in the vendor dashboard survive a second run.

`--reset` is NOT safe in that way. It deletes every listing on the demo
stores, and with them every booking and review against those listings --
including ones a tester made by hand through the website. Re-run without the
flag unless you actually want the catalogue rebuilt from scratch.

Usage:
    docker compose exec api python scripts/seed_demo_services.py
    docker compose exec api python scripts/seed_demo_services.py --reset
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, time, timedelta

# Matches scripts/seed_service_categories.py: running `python scripts/x.py` puts
# scripts/ on sys.path, not the project root, so `import app` would fail.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import hash_password
from app.models.catalog import Store
from app.models.service import (
    Booking,
    Service,
    ServiceAvailabilityRule,
    ServiceCategory,
    ServiceImage,
    ServiceReview,
)
from app.models.user import User

#: Hosts this is allowed to run against. The local Compose database is
#: `postgres`; a developer running the API outside Docker reaches it on
#: localhost. Anything else -- a Neon endpoint, a Coolify host -- is refused.
LOCAL_DB_HOSTS = {"postgres", "localhost", "127.0.0.1"}

#: Each demo provider is its own business with its own login, because that is
#: what a service-only vendor is. The first version of this script attached
#: all five stores to whatever vendor row it found first -- which happened to
#: be a product shop with services switched off, so `_provider_store` resolved
#: that one and every provider endpoint answered 403. Five service stores
#: existed and nobody could manage any of them.
#:
#: Password comes from DEMO_VENDOR_PASSWORD, defaulting to a local-only value.
#: These accounts exist on the local container database and nowhere else --
#: `_refuse_unless_local()` sees to that.
DEMO_VENDOR_PASSWORD = os.environ.get("DEMO_VENDOR_PASSWORD", "Kpalime-Harmattan-41")

#: (category slug, title, summary, pricing_model, booking_type, base_price,
#:  duration_minutes, location_modes, photo query)
#:
#: Prices are in cedis and chosen to look like real Accra rates, because a
#: catalogue where everything costs GH₵100 tells you nothing about whether a
#: price filter works.
DEMO_SERVICES: list[tuple] = [
    ("plumbers", "Emergency plumbing call-out", "Burst pipes, blocked drains and leaking taps — same day across Accra.",
     "fixed", "instant", 180.0, 90, ["customer"], "plumber working pipes"),
    ("electricians", "Home rewiring and fault finding", "Certified electrician for tripping circuits, new sockets and full rewires.",
     "hourly", "request", 90.0, 120, ["customer"], "electrician wiring"),
    ("ac-fridge-repair", "Air conditioner servicing", "Gas top-up, deep clean and fault diagnosis for split and window units.",
     "fixed", "instant", 250.0, 75, ["customer"], "air conditioner repair technician"),
    ("caterers", "Event catering — Ghanaian menu", "Jollof, waakye, grilled tilapia and sides for 20 guests upwards.",
     "quote", "quote", 45.0, None, ["agreed"], "ghanaian food catering buffet"),
    ("photographers", "Event and portrait photography", "Half-day coverage with edited gallery delivered inside a week.",
     "fixed", "request", 1200.0, 240, ["agreed"], "photographer camera event"),
    ("event-planners", "Full event planning and coordination", "Venue, vendors and run-of-show handled end to end.",
     "quote", "quote", 2500.0, None, ["agreed"], "event planning decoration"),
    ("tailors", "Bespoke kaba and slit", "Measured, cut and finished to your fabric and style.",
     "fixed", "request", 350.0, None, ["provider"], "tailor sewing fabric"),
    ("hairdressers", "Braiding and protective styles", "Knotless braids, cornrows and twists at the salon or your home.",
     "fixed", "instant", 220.0, 180, ["provider", "customer"], "hair braiding salon"),
    ("makeup-artists", "Bridal and event makeup", "Trial session included, travel to venue on the day.",
     "fixed", "request", 450.0, 90, ["customer"], "makeup artist bridal"),
    ("private-tutors", "Maths and science tutoring (JHS/SHS)", "Weekly sessions, in person or online, with progress reports.",
     "hourly", "instant", 70.0, 60, ["customer", "remote"], "tutor teaching student"),
    ("phone-laptop-repair", "Phone and laptop repair", "Screens, batteries, charging ports and water damage.",
     "fixed", "instant", 160.0, 60, ["provider"], "phone repair technician"),
    ("mechanics", "Mobile mechanic — diagnostics and service", "Oil, brakes, belts and on-the-spot fault diagnosis.",
     "hourly", "request", 120.0, 120, ["customer"], "car mechanic engine"),
    ("web-app-developers", "Business website build", "Five-page site, mobile-first, live inside two weeks.",
     "quote", "quote", 4500.0, None, ["remote"], "web developer laptop code"),
    ("cleaning-home-help", "Deep house cleaning", "Kitchen, bathrooms, floors and windows — team of two.",
     "fixed", "instant", 300.0, 240, ["customer"], "house cleaning service"),
]

#: (store title, city, the trades this provider covers)
DEMO_PROVIDERS: list[tuple[str, str, list[str], str]] = [
    ("Adom Home Services", "Accra",
     ["plumbers", "electricians", "ac-fridge-repair", "cleaning-home-help"], "handyman tools"),
    ("Serwaa Events & Catering", "Accra",
     ["caterers", "event-planners", "photographers"], "catering chef"),
    ("Nuru Beauty Studio", "Tema",
     ["hairdressers", "makeup-artists", "tailors"], "beauty salon"),
    ("BrightPath Tutors & Tech", "Accra",
     ["private-tutors", "web-app-developers", "phone-laptop-repair"], "study books laptop"),
    ("Kofi Auto Works", "Kumasi", ["mechanics"], "car garage"),
]


#: Reviewers, and what a real review of trade work sounds like: specific,
#: slightly mundane, and about the visit rather than the brand. Emails use
#: example.com, which is reserved and cannot receive mail.
DEMO_REVIEWERS: list[tuple[str, str]] = [
    ("Ama Boateng", "ama.boateng@example.com"),
    ("Kwesi Mensah", "kwesi.mensah@example.com"),
    ("Naa Adjeley", "naa.adjeley@example.com"),
    ("Yaw Osei", "yaw.osei@example.com"),
    ("Efua Danso", "efua.danso@example.com"),
    ("Kojo Appiah", "kojo.appiah@example.com"),
    ("Adwoa Nyarko", "adwoa.nyarko@example.com"),
    ("Selorm Dzidzor", "selorm.dzidzor@example.com"),
]

#: (rating, comment). Weighted towards the good because a provider with
#: listings live has usually earned that -- but not uniformly five stars,
#: which is what makes a rating worth reading.
DEMO_REVIEW_TEXT: list[tuple[int, str]] = [
    (5, "Arrived when he said he would and cleared up after. No complaints."),
    (5, "Quoted on the phone, charged the same on the day. Rare."),
    (4, "Good work. Took about an hour longer than estimated, but he explained why."),
    (5, "Second time using them. Same person came, which I appreciated."),
    (4, "Fine job overall. Had to call once to confirm the time."),
    (5, "Patient with my questions and showed me what had gone wrong."),
    (3, "The work is solid but he came an hour late and didn't call ahead."),
    (5, "Sorted in one visit. I'd been quoted double elsewhere."),
    (4, "Neat, polite, knew what he was doing. Would book again."),
    (5, "Brought his own materials and the price didn't move. Very easy."),
]

#: A reply or two, so the detail page can show that side of the exchange.
DEMO_PROVIDER_REPLIES: dict[int, str] = {
    2: "Thanks — the extra hour was the old conduit, which we replaced at no charge.",
    6: "Apologies for the late arrival. We've added a call-ahead to every job since.",
}


def _refuse_unless_local() -> None:
    """Abort unless this is the local database.

    The repository `.env` points at a hosted Neon branch, and Compose overrides
    it for the container. A developer running this on the host would otherwise
    seed demo listings into a shared environment.
    """
    host = (make_url(settings.database_url).host or "").lower()
    if host not in LOCAL_DB_HOSTS:
        sys.exit(
            f"Refusing to run: the database host is {host!r}, not a local one.\n"
            "This script seeds demo data and is for local development only.\n"
            "Run it inside the stack:  docker compose exec api "
            "python scripts/seed_demo_services.py"
        )


#: Verified Unsplash photo ids, one per trade.
#:
#: `source.unsplash.com/featured/?query` answers 503 now -- it was retired --
#: so a keyword lookup is not available. These are specific photographs, each
#: checked to return an image, because a topical picture is the whole reason to
#: have one: a landscape on "Emergency plumbing" is worse than no photograph.
TRADE_PHOTOS: dict[str, str] = {
    "plumber working pipes": "1581578731548-c64695cc6952",
    "electrician wiring": "1621905251189-08b45d6a269e",
    "air conditioner repair technician": "1614633833026-0820552978b6",
    "ghanaian food catering buffet": "1555244162-803834f70033",
    "photographer camera event": "1452587925148-ce544e77e70d",
    "event planning decoration": "1511795409834-ef04bbd61622",
    "tailor sewing fabric": "1556905055-8f358a7a47b2",
    "hair braiding salon": "1560066984-138dadb4c035",
    "makeup artist bridal": "1487412947147-5cebf100ffc2",
    "tutor teaching student": "1577896851231-70ef18881754",
    "phone repair technician": "1581993192008-63e896f4f744",
    "car mechanic engine": "1486262715619-67b85e0b08d3",
    "web developer laptop code": "1498050108023-c5249f4df085",
    "house cleaning service": "1527515637462-cff94eecc1ac",
    "handyman tools": "1600585154340-be6161a56a0c",
    "catering chef": "1555244162-803834f70033",
    "beauty salon": "1560066984-138dadb4c035",
    "study books laptop": "1498050108023-c5249f4df085",
    "car garage": "1486262715619-67b85e0b08d3",
}


#: Which trades a photograph of tools actually belongs to.
#:
#: The portfolio frames were drawn from WORK_PHOTOS for every listing, so the
#: maths tutoring gallery opened on a cordless drill and a bench of spanners.
#: A gallery of unrelated stock is worse than one photograph, and that goes
#: for plausible-looking stock too.
TOOL_TRADES: frozenset[str] = frozenset(
    {
        "plumber working pipes",
        "electrician wiring",
        "air conditioner repair technician",
        "phone repair technician",
        "car mechanic engine",
        "handyman tools",
        "car garage",
    }
)

#: Generic photographs of tradework, for portfolio frames where no topical
#: picture exists. Each checked to return an image.
WORK_PHOTOS: dict[str, str] = {
    "tools": "1581244277943-fe4a9c777189",
    "workbench": "1572981779307-38b8cabb2407",
    "toolbox": "1504148455328-c376907d081c",
    "handyman": "1621905252507-b35492cc74b4",
    "workshop": "1530124566582-a618bc2615dc",
}


def _photo_by_id(photo_id: str, width: int, height: int) -> bytes | None:
    url = f"https://images.unsplash.com/photo-{photo_id}?w={width}&h={height}&fit=crop&q=80"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            data = response.read()
        return data if data[:2] in (b"\xff\xd8", b"\x89P") else None
    except Exception:
        return None


def _photo(query: str, width: int = 1200, height: int = 800) -> bytes | None:
    """A real photograph for a listing, or None if the network is unavailable.

    Seeded listings are judged on how they look, and a catalogue of grey
    rectangles cannot tell you whether a card design works. Returns None rather
    than failing: the seed is still useful without pictures, and a developer
    offline should not be blocked.
    """
    photo_id = TRADE_PHOTOS.get(query)
    candidates = []
    if photo_id:
        candidates.append(
            f"https://images.unsplash.com/photo-{photo_id}?w={width}&h={height}&fit=crop&q=80"
        )
    # Deterministic per query, so a re-run produces the same catalogue and a
    # screenshot taken yesterday still matches.
    candidates.append(
        f"https://picsum.photos/seed/{urllib.parse.quote(query)}/{width}/{height}"
    )

    for index, url in enumerate(candidates):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                data = response.read()
            if data[:2] in (b"\xff\xd8", b"\x89P"):
                # Say so when the topical photograph was not available and a
                # random one stood in. A dead id used to fail silently: the
                # air-conditioning listing showed a railway station, and the
                # only way to find out was to look at the page.
                if photo_id and index > 0:
                    print(f"  ! no topical photo for {query!r} — using a stand-in")
                return data
        except Exception:
            continue
    print(f"  ! no photograph at all for {query!r}")
    return None


def _upload(data: bytes, key: str) -> str:
    from app.services import object_storage

    object_storage.put_object(key, data, "image/jpeg")
    return object_storage.public_url(key)


def _vendor_for(db, title: str) -> User:
    """The person behind one demo provider, created once and reused.

    A service-only vendor: no products, no shop of goods, just the work they
    do. Email is on example.com, which is reserved and cannot receive mail.
    """
    slug = "".join(ch if ch.isalnum() else "." for ch in title.lower())
    while ".." in slug:
        slug = slug.replace("..", ".")
    email = f"{slug.strip('.')}@example.com"
    vendor = db.scalar(select(User).where(User.email == email))
    if vendor is None:
        vendor = User(
            full_name=title,
            email=email,
            role="vendor",
            # `require_vendor_access` checks `vendor_status`, not the role, so
            # a vendor row without this is refused from every seller endpoint
            # and the dashboard shows "Apply for a vendor account" over a
            # store they already own.
            vendor_status="approved",
            is_verified=True,
            hashed_password=hash_password(DEMO_VENDOR_PASSWORD),
        )
        db.add(vendor)
        db.flush()
    elif str(getattr(vendor.vendor_status, "value", vendor.vendor_status)) != "approved":
        vendor.vendor_status = "approved"
        db.flush()
    return vendor


def _store_for(db, title: str, city: str, logo_query: str) -> Store:
    """A provider store, reusing one that already exists under that name.

    `stores.image_key` is NOT NULL, so a provider without a logo cannot be
    created at all -- and a provider directory of blank avatars would not show
    whether the design works anyway.
    """
    store = db.scalar(select(Store).where(Store.title == title))
    if store is not None:
        # Repair ownership and approval on a plain re-run, not only on
        # --reset: an earlier version of this script pointed every demo store
        # at whatever vendor row it found first, and returning early here is
        # exactly why that wrong owner survived.
        owner = _vendor_for(db, title)
        if store.vendor_user_id != owner.id:
            store.vendor_user_id = owner.id
            db.flush()
        # Backfill a logo that an earlier run could not fetch. The first run
        # here happened while the photo source was returning 503, so these
        # stores were created with a key and no url — and `_store_for`
        # returning early meant no later run ever tried again.
        if not store.image_url and settings.s3_is_configured:
            data = _photo(logo_query, width=400, height=400)
            if data:
                store.image_url = _upload(data, store.image_key or f"stores/demo/{store.id}/logo.jpg")
                db.flush()
        return store

    store_id = f"store-demo-{uuid.uuid4().hex[:10]}"
    key = f"stores/demo/{store_id}/logo.jpg"
    url = None
    if settings.s3_is_configured:
        data = _photo(logo_query, width=400, height=400)
        if data:
            url = _upload(data, key)

    vendor = _vendor_for(db, title)
    store = Store(
        id=store_id,
        slug=title.lower().replace(" ", "-").replace("&", "and").replace("--", "-"),
        title=title,
        city=city,
        region="Greater Accra" if city in {"Accra", "Tema"} else "Ashanti",
        image_key=key,
        image_url=url,
        # Services-only: the point of the demo set is a provider directory, and
        # these stores have no products behind them.
        offerings=["services"],
        provider_verification="verified",
        provider_headline=f"{title} — trusted local professionals",
        provider_bio=(
            f"{title} has worked across {city} for years. Every job booked "
            "through ODOS is covered by the same payment hold and review rules."
        ),
        provider_years_experience=random.randint(4, 15),
        provider_service_areas=[city, "Spintex", "East Legon"],
        vendor_user_id=vendor.id,
        status="active",
    )
    db.add(store)
    db.flush()
    return store


def _seed_availability(db, service: Service) -> None:
    """Working hours, without which an instant listing can never be booked.

    The slot generator has nothing to generate from when a service has no
    rules, so `GET /slots` correctly returns `[]` for every date -- which the
    panel renders as "Nothing free on Wednesday. Try another day." seven days
    running. The first seed created three `instant` listings in exactly that
    state, so the one booking path that does not need the provider to accept
    was unreachable on all of them.

    Monday to Saturday, 08:00--17:00. A trade does not work Sundays here.
    """

    for weekday in range(0, 6):
        db.add(
            ServiceAvailabilityRule(
                id=uuid.uuid4(),
                service_id=service.id,
                weekday=weekday,
                start_time=time(8, 0),
                end_time=time(17, 0),
                is_active=True,
            )
        )


def _reviewers(db) -> list[User]:
    """Demo customers, created once and reused across listings."""
    people: list[User] = []
    for name, email in DEMO_REVIEWERS:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(full_name=name, email=email, role="customer", is_verified=True)
            db.add(user)
            db.flush()
        people.append(user)
    return people


def _seed_reviews(db, service: Service, reviewers: list[User], count: int) -> int:
    """Completed bookings with reviews behind them, and real aggregates.

    The first version of this script set `rating` and `review_count` to random
    numbers with nothing behind them, so the detail page advertised "4.6 · 31
    reviews" over an empty list. A review cannot exist without a booking --
    `uq_service_reviews_booking` is the anti-gaming mechanism -- so each one
    here gets a completed booking, and the aggregates are then computed from
    the rows exactly as `create_service_review` computes them.
    """

    chosen = random.sample(DEMO_REVIEW_TEXT, k=min(count, len(DEMO_REVIEW_TEXT)))
    people = random.sample(reviewers, k=min(len(chosen), len(reviewers)))
    now = datetime.now(UTC)
    written = 0

    for index, ((rating, comment), customer) in enumerate(zip(chosen, people, strict=False)):
        # Spread across the last few months, newest first in the list.
        when = now - timedelta(days=4 + index * 11, hours=random.randint(0, 20))
        price = float(service.base_price or 0.0)
        commission = round(price * 0.01, 2)
        booking = Booking(
            booking_number=f"BKDEMO{uuid.uuid4().hex[:8].upper()}",
            service_id=service.id,
            store_id=service.store_id,
            customer_user_id=customer.id,
            status="completed",
            booking_type=service.booking_type,
            timezone_name="Africa/Accra",
            currency="GHS",
            base_amount=price,
            addons_amount=0.0,
            total_amount=price,
            deposit_amount=0.0,
            amount_paid=price,
            commission_rate=0.01,
            commission_amount=commission,
            provider_net_amount=round(price - commission, 2),
            payment_status="paid",
            scheduled_start_at=when - timedelta(hours=3),
            created_at=when - timedelta(days=2),
        )
        db.add(booking)
        db.flush()
        db.add(
            ServiceReview(
                booking_id=booking.id,
                service_id=service.id,
                store_id=service.store_id,
                customer_user_id=customer.id,
                rating=rating,
                comment=comment,
                provider_response=DEMO_PROVIDER_REPLIES.get(
                    DEMO_REVIEW_TEXT.index((rating, comment))
                ),
                status="published",
                created_at=when,
            )
        )
        written += 1

    db.flush()
    if written:
        service.rating = round(sum(r for r, _ in chosen) / len(chosen), 1)
        service.review_count = written
        # Not every job gets reviewed, so bookings outnumber reviews.
        service.booking_count = written + random.randint(1, 14)
    return written


def _categories_by_slug(db) -> dict[str, ServiceCategory]:
    return {c.slug: c for c in db.scalars(select(ServiceCategory)).all()}


def _attach_photo(db, service: Service, query: str) -> bool:
    """Upload a small gallery through the real object-storage path.

    More than one frame on purpose: the detail page has a gallery and a single
    image gave it nothing to be — so the control never appeared and nobody
    could tell whether it worked.
    """
    if not settings.s3_is_configured:
        return False
    data = _photo(query)
    if not data:
        return False

    from app.services import object_storage

    frames = [(data, False)]
    # Portfolio frames come from a short list of verified work photographs,
    # picked deterministically from the trade name -- but only where a
    # photograph of tools is a photograph of that trade's work.
    #
    # The first attempt appended `f"{query} workshop tools"`, which is not a
    # key in TRADE_PHOTOS, so every extra frame fell through to the random
    # fallback: a plumbing listing showed a beach and a bridge. The second
    # attempt fixed the ids but applied them everywhere, which put a drill in
    # the tutoring gallery.
    if query in TOOL_TRADES:
        picks = sorted(WORK_PHOTOS)
        start = sum(ord(c) for c in query) % len(picks)
        for offset in range(2):
            more = _photo_by_id(WORK_PHOTOS[picks[(start + offset) % len(picks)]], 900, 700)
            if more:
                frames.append((more, True))

    for index, (body, is_portfolio) in enumerate(frames):
        key = f"services/demo/{service.id}/{uuid.uuid4().hex}.jpg"
        object_storage.put_object(key, body, "image/jpeg")
        db.add(
            ServiceImage(
                id=uuid.uuid4(),
                service_id=service.id,
                image_key=key,
                image_url=object_storage.public_url(key),
                sort_order=index,
                is_portfolio=is_portfolio,
            )
        )
    # `Service.image_url` is derived from the first non-portfolio image, not a
    # column, so adding the rows is the whole job -- assigning it raises.
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reset",
        action="store_true",
        help="remove previously seeded demo listings first (demo stores only)",
    )
    args = parser.parse_args()

    _refuse_unless_local()
    db = SessionLocal()
    random.seed(20261222)  # stable ratings across runs, so screenshots match

    try:
        categories = _categories_by_slug(db)
        if not categories:
            sys.exit(
                "No service categories found. Run scripts/seed_service_categories.py first."
            )

        if args.reset:
            demo_stores = db.scalars(select(Store).where(Store.id.like("store-demo-%"))).all()
            ids = [s.id for s in demo_stores]
            if ids:
                service_ids = list(
                    db.scalars(select(Service.id).where(Service.store_id.in_(ids))).all()
                )
                if service_ids:
                    # Bookings first. `bookings.service_id` is ON DELETE
                    # RESTRICT in the database -- deliberately, since a
                    # service disappearing must not take its booking history
                    # with it -- so deleting the listings while the seeded
                    # bookings exist fails outright. Reviews cascade from
                    # their booking.
                    db.query(ServiceReview).filter(
                        ServiceReview.service_id.in_(service_ids)
                    ).delete(synchronize_session=False)
                    db.query(Booking).filter(
                        Booking.service_id.in_(service_ids)
                    ).delete(synchronize_session=False)
                    db.query(ServiceImage).filter(
                        ServiceImage.service_id.in_(service_ids)
                    ).delete(synchronize_session=False)
                    db.flush()
                    db.query(Service).filter(Service.id.in_(service_ids)).delete(
                        synchronize_session=False
                    )
                db.flush()
            print(f"reset: cleared listings from {len(ids)} demo store(s)")

        trade_to_store: dict[str, Store] = {}
        for title, city, trades, logo_query in DEMO_PROVIDERS:
            store = _store_for(db, title, city, logo_query)
            for trade in trades:
                trade_to_store[trade] = store

        reviewers = _reviewers(db)
        created = skipped = photographed = reviewed = 0
        for (
            cat_slug, title, summary, pricing_model, booking_type,
            base_price, duration, location_modes, photo_query,
        ) in DEMO_SERVICES:
            category = categories.get(cat_slug)
            store = trade_to_store.get(cat_slug)
            if category is None or store is None:
                print(f"  skip {title!r}: no category {cat_slug!r} or no provider")
                continue

            slug = title.lower().replace(" ", "-").replace("—", "").replace("--", "-")
            slug = "".join(ch for ch in slug if ch.isalnum() or ch == "-").strip("-")
            if db.scalar(select(Service).where(Service.slug == slug)):
                skipped += 1
                continue

            service = Service(
                id=f"svc_demo_{uuid.uuid4().hex[:16]}",
                slug=slug,
                store_id=store.id,
                # Denormalised from the store, exactly as
                # `create_provider_service` does it. Leaving it null gives
                # every booking a null `provider_user_id`, and the owner then
                # cannot accept their own bookings.
                vendor_user_id=store.vendor_user_id,
                title=title,
                summary=summary,
                description=(
                    f"{summary}\n\nBooked through ODOS, so payment is held until the "
                    "work is done and both sides have a record of what was agreed."
                ),
                # The trade itself, not its parent group.
                #
                # `ServiceWrite` offers both fields, but the vendor editor only
                # ever sends `category_id`, and the discovery page counts
                # listings per trade off that same field. Seeding the parent
                # here produced a catalogue where every trade tile read "0
                # providers" while the listings were plainly there.
                category_id=category.id,
                pricing_model=pricing_model,
                booking_type=booking_type,
                payment_timing="free" if booking_type == "quote" else "upfront",
                base_price=base_price,
                currency="GHS",
                duration_minutes=duration,
                location_modes=location_modes,
                service_areas=[store.city, "Spintex", "East Legon"],
                buffer_minutes=15,
                lead_time_hours=2,
                max_advance_days=60,
                # The detail page already renders these; the first seed left
                # them null, so half that page was empty and it looked like a
                # design problem rather than missing content.
                requirements_note=(
                    "Clear access to the work area, and someone over 18 on site. "
                    "Parking nearby if you have it."
                ),
                cancellation_policy=(
                    "Free to cancel up to 12 hours before the start time. "
                    "After that, half the fee covers the slot that was held."
                ),
                status="active",
                # Deliberately left at their defaults: `_seed_reviews` computes
                # them from the rows it writes, so the rating on a card is the
                # average of reviews a visitor can actually open and read.
            )
            db.add(service)
            db.flush()
            if _attach_photo(db, service, photo_query):
                photographed += 1
            _seed_availability(db, service)
            reviewed += _seed_reviews(db, service, reviewers, random.randint(3, 8))
            created += 1
            print(f"  + {title}  ({store.title})")

        db.commit()
        print(
            f"\ndone: {created} created, {skipped} already present, "
            f"{photographed} with photographs, {reviewed} reviews written"
        )
        print(f"total active listings: {db.scalar(select(Service).where(Service.status == 'active')) is not None and db.query(Service).filter(Service.status == 'active').count()}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
