"""The Resources hub: public library, engagement, and the admin desk.

What is pinned here, and why each matters:

* Visibility. A draft, archived or future-scheduled resource must never reach
  the public — not in a list, not on its own URL, not as someone's "related".
* Members-only. Needs a signed-in viewer whose audience overlaps; admins pass.
* Viewer audience comes from what the viewer's store actually does.
* Counting is honest: one view per viewer per day, one changeable vote.
* Nothing an admin types can become a script: javascript:/data: links,
  HTML, malformed blocks and pasted embed URLs are refused.
* Permissions: `resources.view` reads, `resources.manage` writes.

Database-backed: runs against the migrated Postgres test database, inside a
rolled-back transaction per test (see conftest).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.core.resource_links import check_safe_url, resolve_video
from app.models import GuideVideo, Resource, ResourceCategory, User, UserRole
from app.models.catalog import Store
from app.models.resource import ResourceSearchMiss, ResourceSection, ResourceView
from app.schemas.resource import ResourceCreate, ResourceWrite, body_plain_text

BODY = [{"type": "paragraph", "text": "A short and useful paragraph about the feature."}]


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def client_as(db):
    from app.main import app

    def _client(user):
        def _current_user():
            if user is None:
                raise HTTPException(status_code=401, detail="Not authenticated")
            return user

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = _current_user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app, raise_server_exceptions=True)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def tag():
    """A tag no seeded or other test resource carries, to scope list queries."""
    return f"t{uuid.uuid4().hex[:10]}"


@pytest.fixture
def make_resource(db):
    def _make(**overrides) -> Resource:
        suffix = uuid.uuid4().hex[:10]
        values = {
            "slug": f"test-{suffix}",
            "kind": "guide",
            "status": "published",
            "title": f"Test resource {suffix}",
            "summary": "A summary.",
            "body": BODY,
            "body_text": body_plain_text(BODY),
            "search_keywords": "",
            "tags": [],
            "audiences": ["everyone"],
            "published_at": datetime.now(UTC) - timedelta(hours=1),
            "related_ids": [],
            "cta_requires": "none",
        }
        values.update(overrides)
        if "tags" in overrides:
            values["search_keywords"] = " ".join(overrides["tags"])
        resource = Resource(**values)
        db.add(resource)
        db.flush()
        return resource

    return _make


@pytest.fixture
def make_vendor(db, make_user):
    def _make(offerings: list[str] | None) -> User:
        user = make_user("vendor")
        suffix = uuid.uuid4().hex[:10]
        store = Store(
            id=f"st_res_{suffix}", slug=f"res-{suffix}", title="Resource Test Store",
            image_key="k.jpg", vendor_user_id=user.id,
        )
        store.offerings = offerings
        db.add(store)
        db.flush()
        return user

    return _make


@pytest.fixture
def super_admin(db):
    from app.services.admin_rbac import SUPER_ADMIN_FLAG

    user = User(
        full_name="Res Super",
        email=f"res-super-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.ADMIN,
        admin_permission=SUPER_ADMIN_FLAG,
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def rbac_admin(db):
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)

    def _make(codes: set[str]) -> User:
        user = User(
            full_name="Res Admin",
            email=f"res-admin-{uuid.uuid4().hex[:10]}@example.com",
            role=UserRole.ADMIN,
            admin_permission="rbac",
        )
        db.add(user)
        role = AdminRole(
            slug=f"res-role-{uuid.uuid4().hex[:10]}", name=f"Res role {uuid.uuid4().hex[:6]}",
            description="", is_system=False, is_active=True,
        )
        db.add(role)
        db.flush()
        for code in codes:
            db.add(AdminRolePermission(role_id=role.id, permission_code=code))
        db.add(AdminUserRole(user_id=user.id, role_id=role.id))
        db.flush()
        return user

    return _make


def _slugs(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["slug"] for item in response.json()["items"]]


# --------------------------------------------------------------------------
# Public listing, search, filters, sort
# --------------------------------------------------------------------------


def test_list_returns_only_public_resources(client_as, make_resource, tag):
    live = make_resource(tags=[tag])
    make_resource(tags=[tag], status="draft")
    make_resource(tags=[tag], status="archived")
    make_resource(tags=[tag], published_at=datetime.now(UTC) + timedelta(days=2))

    response = client_as(None).get("/api/resources", params={"tag": tag})
    assert _slugs(response) == [live.slug]
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert "body" not in item
    assert item["stats"] == {"views": 0, "helpful": 0, "not_helpful": 0}


def test_unpublished_and_scheduled_resources_404_by_slug(client_as, make_resource):
    client = client_as(None)
    for overrides in (
        {"status": "draft"},
        {"status": "archived"},
        {"published_at": datetime.now(UTC) + timedelta(hours=3)},
    ):
        hidden = make_resource(**overrides)
        assert client.get(f"/api/resources/{hidden.slug}").status_code == 404
        assert client.post(f"/api/resources/{hidden.slug}/view", json={}).status_code == 404
    assert client.get("/api/resources/does-not-exist").status_code == 404


def test_vendor_audience_filters_include_hybrid_material(client_as, make_resource, tag):
    hybrid = make_resource(tags=[tag], audiences=["hybrid_vendors"])
    shoppers = make_resource(tags=[tag], audiences=["shoppers"])
    client = client_as(None)
    for audience in ("product_vendors", "service_providers"):
        found = _slugs(client.get("/api/resources", params={"tag": tag, "audience": audience}))
        assert found == [hybrid.slug]
    assert _slugs(client.get("/api/resources", params={"tag": tag, "audience": "shoppers"})) == [shoppers.slug]


def test_home_audience_filter_keeps_that_audience_and_everyone(client_as, db, make_resource):
    vendor = make_resource(audiences=["product_vendors"])
    general = make_resource(audiences=["everyone"])
    shopper = make_resource(audiences=["shoppers"])
    db.add(ResourceSection(
        title="Audience row", kind="collection", sort_order=-5,
        config={"resource_ids": [str(vendor.id), str(general.id), str(shopper.id)]},
    ))
    db.flush()
    body = client_as(None).get("/api/resources/home", params={"audience": "product_vendors"}).json()
    row = next(s for s in body["sections"] if s["title"] == "Audience row")
    assert [r["slug"] for r in row["resources"]] == [vendor.slug, general.slug]


def test_filters_by_kind_category_audience_and_tag(client_as, db, make_resource, tag):
    category = ResourceCategory(slug=f"cat-{tag}", title="Test category")
    db.add(category)
    db.flush()
    guide = make_resource(tags=[tag], kind="guide", category_id=category.id)
    tip = make_resource(tags=[tag], kind="tip", audiences=["service_providers"])

    client = client_as(None)
    assert _slugs(client.get("/api/resources", params={"tag": tag, "kind": "tip"})) == [tip.slug]
    assert _slugs(client.get("/api/resources", params={"category": category.slug})) == [guide.slug]
    assert _slugs(
        client.get("/api/resources", params={"tag": tag, "audience": "service_providers"})
    ) == [tip.slug]
    assert client.get("/api/resources", params={"kind": "nonsense"}).status_code == 422


def test_sort_newest_and_popular(client_as, db, make_resource, tag):
    older = make_resource(tags=[tag], published_at=datetime.now(UTC) - timedelta(days=3))
    newer = make_resource(tags=[tag], published_at=datetime.now(UTC) - timedelta(days=1))
    client = client_as(None)
    assert _slugs(client.get("/api/resources", params={"tag": tag, "sort": "newest"})) == [
        newer.slug, older.slug,
    ]
    for visitor in ("visitor-aaaa1111", "visitor-bbbb2222"):
        client.post(f"/api/resources/{older.slug}/view", json={"visitor_id": visitor})
    assert _slugs(client.get("/api/resources", params={"tag": tag, "sort": "popular"})) == [
        older.slug, newer.slug,
    ]


def test_search_ranks_title_matches_and_falls_back_to_partial_words(client_as, make_resource, tag):
    word = f"zebra{uuid.uuid4().hex[:6]}"
    in_title = make_resource(title=f"All about {word}", tags=[tag])
    in_body = make_resource(
        tags=[tag],
        body=[{"type": "paragraph", "text": f"Mentions {word} in passing."}],
        body_text=f"Mentions {word} in passing.",
    )
    client = client_as(None)
    assert _slugs(client.get("/api/resources", params={"q": word})) == [in_title.slug, in_body.slug]
    # A prefix is not a whole word for full-text search; the ILIKE fallback finds it.
    assert in_title.slug in _slugs(client.get("/api/resources", params={"q": word[:-2]}))


def test_zero_result_search_is_recorded_anonymously(client_as, db):
    term = f"Nothing Matches {uuid.uuid4().hex[:8]}"
    client = client_as(None)
    for _ in range(2):
        response = client.get("/api/resources", params={"q": f"  {term}  "})
        assert response.json()["total"] == 0
    row = db.query(ResourceSearchMiss).filter_by(term=term.lower()).one()
    assert row.count == 2
    assert row.day == datetime.now(UTC).date()


def test_search_miss_terms_are_capped_at_80_characters(client_as, db):
    term = "q" + uuid.uuid4().hex * 4  # 129 characters, no match
    client_as(None).get("/api/resources", params={"q": term})
    assert db.query(ResourceSearchMiss).filter_by(term=term[:80]).one().count == 1


# --------------------------------------------------------------------------
# Members-only and viewer audience
# --------------------------------------------------------------------------


def test_members_only_needs_a_matching_signed_in_viewer(
    client_as, make_resource, make_user, make_vendor, super_admin, tag
):
    secret = make_resource(tags=[tag], is_members_only=True, audiences=["product_vendors"])

    guest = client_as(None)
    response = guest.get(f"/api/resources/{secret.slug}")
    assert response.status_code == 401
    assert response.headers["X-Error-Code"] == "RESOURCE_MEMBERS_ONLY"
    assert _slugs(guest.get("/api/resources", params={"tag": tag})) == []

    shopper = client_as(make_user())
    assert shopper.get(f"/api/resources/{secret.slug}").status_code == 403

    vendor = client_as(make_vendor(["products"]))
    assert vendor.get(f"/api/resources/{secret.slug}").status_code == 200
    assert _slugs(vendor.get("/api/resources", params={"tag": tag})) == [secret.slug]

    assert client_as(super_admin).get(f"/api/resources/{secret.slug}").status_code == 200


def test_members_only_for_everyone_means_any_signed_in_user(client_as, make_resource, make_user):
    resource = make_resource(is_members_only=True, audiences=["everyone"])
    assert client_as(None).get(f"/api/resources/{resource.slug}").status_code == 401
    assert client_as(make_user()).get(f"/api/resources/{resource.slug}").status_code == 200


@pytest.mark.parametrize(
    ("offerings", "expected"),
    [
        (["products"], ["shoppers", "product_vendors"]),
        (None, ["shoppers", "product_vendors"]),
        (["services"], ["shoppers", "service_providers"]),
        (
            ["products", "services"],
            ["shoppers", "product_vendors", "service_providers", "hybrid_vendors"],
        ),
    ],
)
def test_viewer_audience_comes_from_the_store(client_as, make_vendor, offerings, expected):
    response = client_as(make_vendor(offerings)).get("/api/resources/home")
    assert response.status_code == 200, response.text
    assert response.json()["audience"] == expected


def test_viewer_audience_for_shoppers_and_guests(client_as, make_user):
    assert client_as(None).get("/api/resources/home").json()["audience"] == []
    assert client_as(make_user()).get("/api/resources/home").json()["audience"] == ["shoppers"]


def test_a_deleted_store_does_not_make_a_vendor(client_as, db, make_vendor):
    user = make_vendor(["products"])
    store = db.query(Store).filter_by(vendor_user_id=user.id).one()
    store.deleted_at = datetime.now(UTC)
    db.flush()
    assert client_as(user).get("/api/resources/home").json()["audience"] == ["shoppers"]


# --------------------------------------------------------------------------
# Home and detail
# --------------------------------------------------------------------------


def test_home_resolves_sections_and_omits_empty_ones(client_as, db, make_resource):
    picked = make_resource()
    hidden = make_resource(status="draft")
    collection = ResourceSection(
        title="Test collection", kind="collection",
        config={"resource_ids": [str(hidden.id), str(picked.id)]}, sort_order=-2,
    )
    empty = ResourceSection(
        title="Empty collection", kind="collection", config={"resource_ids": [str(hidden.id)]},
        sort_order=-1,
    )
    db.add_all([collection, empty])
    db.flush()

    body = client_as(None).get("/api/resources/home").json()
    sections = {section["title"]: section for section in body["sections"]}
    assert [r["slug"] for r in sections["Test collection"]["resources"]] == [picked.slug]
    assert "Empty collection" not in sections
    assert all(set(c) >= {"id", "slug", "title", "count"} for c in body["categories"])
    assert all(set(k) == {"kind", "count"} for k in body["kinds"])


def test_seeded_library_is_present_and_safe(db):
    """The migration's seed: published written content, video drafts only."""
    from app.controllers.resource_controller import public_clauses

    published = db.query(Resource).filter(*public_clauses()).all()
    seeded = [r for r in published if r.slug in {"getting-started-on-odos", "using-vouchers"}]
    assert len(seeded) == 2
    videos = db.query(Resource).filter(Resource.kind == "video", Resource.slug.like("video-%")).all()
    assert videos and all(v.status == "draft" and not v.video_url for v in videos)
    assert not db.query(Resource).filter(Resource.kind == "story").count()
    for resource in published:
        if resource.cta_href:
            check_safe_url(resource.cta_href)
            assert resource.cta_href.startswith("/")


def test_detail_has_body_related_and_viewer_state(client_as, db, make_resource, make_user, tag):
    category = ResourceCategory(slug=f"cat-{tag}", title="Related category")
    db.add(category)
    db.flush()
    picked = make_resource(tags=[tag])
    same_category = make_resource(category_id=category.id)
    draft = make_resource(status="draft", category_id=category.id)
    main = make_resource(category_id=category.id, related_ids=[picked.id, draft.id])

    user = make_user()
    client = client_as(user)
    detail = client.get(f"/api/resources/{main.slug}").json()
    assert detail["body"] == BODY
    related = [r["slug"] for r in detail["related"]]
    assert related[0] == picked.slug
    assert same_category.slug in related
    assert draft.slug not in related
    assert len(related) <= 6
    assert detail["viewer"] == {"bookmarked": False, "feedback": None}
    assert detail["category"]["slug"] == category.slug

    signed_out = client_as(None).get(f"/api/resources/{main.slug}").json()
    assert signed_out["viewer"] == {"bookmarked": None, "feedback": None}


# --------------------------------------------------------------------------
# Engagement
# --------------------------------------------------------------------------


def test_views_are_counted_once_per_viewer_per_day(client_as, db, make_resource, make_user):
    resource = make_resource()
    guest = client_as(None)
    for _ in range(3):
        assert guest.post(
            f"/api/resources/{resource.slug}/view", json={"visitor_id": "visitor-12345678"}
        ).status_code == 204
    guest.post(f"/api/resources/{resource.slug}/view", json={"visitor_id": "visitor-87654321"})
    # No id at all: accepted, not counted.
    assert guest.post(f"/api/resources/{resource.slug}/view").status_code == 204
    user = make_user()
    client_as(user).post(f"/api/resources/{resource.slug}/view", json={})
    client_as(user).post(f"/api/resources/{resource.slug}/view", json={})

    assert db.query(ResourceView).filter_by(resource_id=resource.id).count() == 3
    detail = guest.get(f"/api/resources/{resource.slug}").json()
    assert detail["stats"]["views"] == 3
    # The visitor id itself is never stored.
    keys = [v.viewer_key for v in db.query(ResourceView).filter_by(resource_id=resource.id)]
    assert all(len(k) == 64 and "visitor" not in k for k in keys)


def test_view_rejects_a_malformed_visitor_id(client_as, make_resource):
    resource = make_resource()
    response = client_as(None).post(
        f"/api/resources/{resource.slug}/view", json={"visitor_id": "<script>"}
    )
    assert response.status_code == 422


def test_feedback_is_one_vote_per_visitor_and_changeable(client_as, make_resource, make_user):
    resource = make_resource()
    guest = client_as(None)
    url = f"/api/resources/{resource.slug}/feedback"
    assert guest.post(url, json={"helpful": True, "visitor_id": "visitor-aaaa0000"}).json() == {
        "helpful": 1, "not_helpful": 0,
    }
    assert guest.post(url, json={"helpful": True, "visitor_id": "visitor-aaaa0000"}).json() == {
        "helpful": 1, "not_helpful": 0,
    }
    assert guest.post(url, json={"helpful": False, "visitor_id": "visitor-aaaa0000"}).json() == {
        "helpful": 0, "not_helpful": 1,
    }
    user = make_user()
    assert client_as(user).post(url, json={"helpful": True}).json() == {"helpful": 1, "not_helpful": 1}
    detail = client_as(user).get(f"/api/resources/{resource.slug}").json()
    assert detail["viewer"]["feedback"] == "helpful"

    # Dependency overrides are app-wide: switch back to signed out explicitly.
    guest = client_as(None)
    # Anonymous with no visitor id cannot vote.
    assert guest.post(url, json={"helpful": True}).status_code == 422
    guest_detail = guest.get(
        f"/api/resources/{resource.slug}", params={"visitor_id": "visitor-aaaa0000"}
    ).json()
    assert guest_detail["viewer"]["feedback"] == "not_helpful"


def test_bookmarks_need_sign_in_and_round_trip(client_as, make_resource, make_user):
    resource = make_resource()
    assert client_as(None).put(f"/api/resources/{resource.slug}/bookmark").status_code == 401
    assert client_as(None).get("/api/resources/me/bookmarks").status_code == 401

    user = make_user()
    client = client_as(user)
    assert client.put(f"/api/resources/{resource.slug}/bookmark").status_code == 204
    assert client.put(f"/api/resources/{resource.slug}/bookmark").status_code == 204
    assert _slugs(client.get("/api/resources/me/bookmarks")) == [resource.slug]
    assert client.get(f"/api/resources/{resource.slug}").json()["viewer"]["bookmarked"] is True
    assert client.delete(f"/api/resources/{resource.slug}/bookmark").status_code == 204
    assert _slugs(client.get("/api/resources/me/bookmarks")) == []


def test_history_lists_recently_viewed_public_resources(client_as, db, make_resource, make_user):
    first, second = make_resource(), make_resource()
    user = make_user()
    client = client_as(user)
    client.post(f"/api/resources/{first.slug}/view", json={})
    client.post(f"/api/resources/{second.slug}/view", json={})
    db.query(ResourceView).filter_by(resource_id=first.id).update(
        {"last_viewed_at": datetime.now(UTC) - timedelta(hours=1)}
    )
    assert _slugs(client.get("/api/resources/me/history")) == [second.slug, first.slug]
    second.status = "archived"
    db.flush()
    assert _slugs(client.get("/api/resources/me/history")) == [first.slug]


def test_play_events_are_deduplicated(client_as, db, make_resource):
    from app.models.resource import ResourcePlayEvent

    resource = make_resource(kind="video", video_url="https://youtu.be/dQw4w9WgXcQ", video_provider="youtube")
    client = client_as(None)
    for event in ("play", "play", "complete"):
        assert client.post(
            f"/api/resources/{resource.slug}/play", json={"visitor_id": "visitor-play0001", "event": event}
        ).status_code == 204
    assert db.query(ResourcePlayEvent).filter_by(resource_id=resource.id).count() == 2


def test_suggestions_are_rate_limited_per_person(client_as, make_user):
    client = client_as(make_user())
    codes = [
        client.post("/api/resources/suggestions", json={"topic": f"Topic number {i}"}).status_code
        for i in range(6)
    ]
    assert codes == [201] * 5 + [429]


def test_suggestions_accept_guests_and_validate(client_as, db):
    from app.models.resource import ResourceSuggestion

    client = client_as(None)
    response = client.post(
        "/api/resources/suggestions",
        json={"topic": "How do refunds to mobile money work?", "audience": "shoppers"},
    )
    assert response.status_code == 201, response.text
    row = db.get(ResourceSuggestion, uuid.UUID(response.json()["id"]))
    assert row.status == "new" and row.user_id is None
    assert client.post("/api/resources/suggestions", json={"topic": "hi"}).status_code == 422
    assert client.post(
        "/api/resources/suggestions", json={"topic": "<b>bold</b> topic please"}
    ).status_code == 422


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html;base64,PHNjcmlwdD4=",
        "http://example.com",
        "//evil.example.com/path",
        "/\\evil.example.com",
        "vbscript:msgbox",
        "https://user:pass@example.com",
        "/path with space",
    ],
)
def test_unsafe_urls_are_rejected(url):
    with pytest.raises(ValueError):
        check_safe_url(url)
    with pytest.raises(ValidationError):
        ResourceWrite(cta_label="Go", cta_href=url)


@pytest.mark.parametrize("url", ["/seller/vouchers", "/account?tab=vouchers", "https://odos.example/x"])
def test_safe_urls_are_accepted(url):
    assert check_safe_url(url) == url


@pytest.mark.parametrize(
    ("url", "provider", "embed"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", "youtube", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"),
        ("https://vimeo.com/123456789", "vimeo", "https://player.vimeo.com/video/123456789"),
        ("https://vimeo.com/123456789/abcdef1234", "vimeo", "https://player.vimeo.com/video/123456789?h=abcdef1234"),
        ("https://player.vimeo.com/video/42", "vimeo", "https://player.vimeo.com/video/42"),
        ("https://res.cloudinary.com/demo/video/upload/v1/a.mp4", "cloudinary", None),
    ],
)
def test_video_urls_resolve_to_safe_embeds(url, provider, embed):
    assert resolve_video(url, None) == (provider, url, embed)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=not-an-id",
        "https://www.youtube.com/channel/UC123",
        "https://vimeo.com/channels/staffpicks",
        "https://example.com/page.html",
        "http://youtu.be/dQw4w9WgXcQ",
        "javascript:alert(1)",
    ],
)
def test_bad_video_urls_are_rejected(url):
    with pytest.raises(ValueError):
        resolve_video(url, None)


@pytest.mark.parametrize(
    "body",
    [
        [{"type": "paragraph"}],
        [{"type": "paragraph", "text": "<script>alert(1)</script>"}],
        [{"type": "paragraph", "text": "See [this](javascript:alert(1))"}],
        [{"type": "image", "url": "data:image/png;base64,AAAA"}],
        [{"type": "steps", "items": []}],
        [{"type": "video", "url": "https://x"}],
        [{"type": "paragraph", "text": "ok", "html": "<b>"}],
        [{"type": "qa", "items": [{"q": "Question?"}]}],
    ],
)
def test_malformed_body_blocks_are_rejected(body):
    with pytest.raises(ValidationError):
        ResourceCreate(kind="guide", title="T", body=body)


def test_valid_body_blocks_round_trip():
    body = [
        {"type": "heading", "text": "Start"},
        {"type": "paragraph", "text": "Read **this** and [that](/help) or [this](https://odos.example)."},
        {"type": "steps", "items": [{"title": "One", "text": "Do it", "image_url": "/img.png"}]},
        {"type": "tip", "text": "_Nice_"},
        {"type": "image", "url": "https://cdn.example/a.png", "caption": "Look"},
        {"type": "list", "items": ["a", "b"]},
        {"type": "qa", "items": [{"q": "Why?", "a": "Because."}]},
    ]
    payload = ResourceCreate(kind="guide", title="T", body=body)
    assert [b.model_dump(exclude_none=True) for b in payload.body] == body
    assert "that" in body_plain_text(body) and "**" not in body_plain_text(body)


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------


def test_admin_create_edit_publish_unpublish_archive_restore(client_as, super_admin, tag):
    client = client_as(super_admin)
    created = client.post(
        "/api/admin/resources",
        json={"kind": "guide", "title": "Using Vouchers, Properly!", "tags": [tag.upper()]},
    )
    assert created.status_code == 201, created.text
    resource = created.json()
    assert resource["status"] == "draft"
    assert resource["slug"] == "using-vouchers-properly"
    assert resource["tags"] == [tag]
    assert resource["created_by"] == "Res Super"
    rid = resource["id"]

    # Not publishable yet: no summary, no body.
    assert client.post(f"/api/admin/resources/{rid}/publish").status_code == 422

    patched = client.patch(
        f"/api/admin/resources/{rid}",
        json={"summary": "How to save money.", "body": BODY, "cta_label": "Open vouchers",
              "cta_href": "/account?tab=vouchers", "cta_requires": "signed_in"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["reading_minutes"] == 1
    assert patched.json()["cta"] == {
        "label": "Open vouchers", "href": "/account?tab=vouchers", "requires": "signed_in",
    }

    # A second resource with the same title gets its own address.
    other = client.post("/api/admin/resources", json={"kind": "tip", "title": "Using vouchers properly"})
    assert other.json()["slug"] == "using-vouchers-properly-2"

    def public_status() -> int:
        # Overrides are app-wide, so look as a guest and then switch back.
        code = client_as(None).get("/api/resources/using-vouchers-properly").status_code
        client_as(super_admin)
        return code

    assert public_status() == 404

    published = client.post(f"/api/admin/resources/{rid}/publish", json={})
    assert published.status_code == 200 and published.json()["status"] == "published"
    assert public_status() == 200

    assert client.post(f"/api/admin/resources/{rid}/unpublish").json()["status"] == "draft"
    assert public_status() == 404
    assert client.post(f"/api/admin/resources/{rid}/archive").json()["status"] == "archived"
    assert client.post(f"/api/admin/resources/{rid}/restore").json()["status"] == "draft"

    listed = client.get("/api/admin/resources", params={"q": "properly"}).json()
    assert {item["id"] for item in listed["items"]} >= {rid, other.json()["id"]}
    assert listed["total"] >= 2


def test_admin_can_create_published_in_one_step_when_complete(client_as, super_admin):
    client = client_as(super_admin)
    incomplete = client.post(
        "/api/admin/resources", json={"kind": "guide", "title": "Straight out", "status": "published"}
    )
    assert incomplete.status_code == 422
    complete = client.post(
        "/api/admin/resources",
        json={"kind": "tip", "title": "Straight out", "summary": "Short.", "body": BODY,
              "status": "published", "id": str(uuid.uuid4()), "stats": {"views": 99}},
    )
    assert complete.status_code == 201, complete.text
    assert complete.json()["status"] == "published"
    assert complete.json()["published_at"] is not None
    assert complete.json()["stats"]["views"] == 0


def test_admin_scheduled_publish_stays_hidden_until_due(client_as, super_admin, make_resource):
    resource = make_resource(status="draft")
    client = client_as(super_admin)
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    response = client.post(f"/api/admin/resources/{resource.id}/publish", json={"published_at": future})
    assert response.status_code == 200
    assert response.json()["is_scheduled"] is True
    # The admin list's "published" filter includes scheduled items.
    listed = client.get("/api/admin/resources", params={"status": "published", "limit": 200}).json()
    assert str(resource.id) in {item["id"] for item in listed["items"]}
    assert client_as(None).get(f"/api/resources/{resource.slug}").status_code == 404


def test_admin_delete_only_drafts(client_as, super_admin, make_resource):
    client = client_as(super_admin)
    published = make_resource()
    response = client.delete(f"/api/admin/resources/{published.id}")
    assert response.status_code == 409
    assert "Archive" in response.json()["detail"]
    draft = make_resource(status="draft")
    assert client.delete(f"/api/admin/resources/{draft.id}").json() == {"success": True}
    assert client.get(f"/api/admin/resources/{draft.id}").status_code == 404


def test_admin_preview_shows_drafts(client_as, super_admin, make_resource):
    draft = make_resource(status="draft")
    preview = client_as(super_admin).get(f"/api/admin/resources/{draft.id}/preview")
    assert preview.status_code == 200
    assert preview.json()["slug"] == draft.slug and preview.json()["body"] == BODY


def test_admin_rejects_unsafe_input(client_as, super_admin):
    client = client_as(super_admin)
    for payload in (
        {"kind": "guide", "title": "X", "cta_label": "Go", "cta_href": "javascript:alert(1)"},
        {"kind": "guide", "title": "X", "cover_image_url": "data:image/png;base64,AAAA"},
        {"kind": "guide", "title": "X", "cta_label": "Go"},
        {"kind": "guide", "title": "<img src=x onerror=alert(1)>"},
        {"kind": "video", "title": "X", "video_url": "https://example.com/page"},
        {"kind": "guide", "title": "X", "audiences": []},
        {"kind": "guide", "title": "X", "tags": [f"t{i}" for i in range(11)]},
        {"kind": "guide", "title": "X", "slug": "Not A Slug"},
    ):
        response = client.post("/api/admin/resources", json=payload)
        assert response.status_code == 422, (payload, response.text)


def test_admin_errors_point_at_the_field(client_as, super_admin, make_resource):
    client = client_as(super_admin)
    response = client.post(
        "/api/admin/resources",
        json={"kind": "video", "title": "X", "video_url": "https://example.com/page"},
    )
    assert response.status_code == 422
    assert response.json()["errors"][0]["loc"] == ["body", "video_url"]

    response = client.post("/api/admin/resources", json={"kind": "guide", "title": "X", "cta_label": "Go"})
    assert response.json()["errors"][0]["loc"] == ["body", "cta_href"]

    response = client.post(
        "/api/admin/resources", json={"kind": "guide", "title": "X", "category_id": str(uuid.uuid4())}
    )
    assert response.json()["errors"][0]["loc"] == ["body", "category_id"]

    # Schema errors carry the field too, without echoing the input.
    response = client.post("/api/admin/resources", json={"kind": "guide", "title": "X", "slug": "Bad Slug"})
    [error] = response.json()["errors"]
    assert error["loc"] == ["body", "slug"] and "input" not in error

    draft = make_resource(status="draft", summary="", body=[])
    response = client.post(f"/api/admin/resources/{draft.id}/publish")
    assert {tuple(e["loc"]) for e in response.json()["errors"]} == {("body", "summary"), ("body", "body")}

    taken = make_resource()
    response = client.post("/api/admin/resources", json={"kind": "guide", "title": "X", "slug": taken.slug})
    assert response.status_code == 409 and "slug" in response.json()["detail"]


def test_admin_flat_fields_round_trip(client_as, super_admin):
    client = client_as(super_admin)
    payload = {
        "kind": "video", "title": "Flat video", "summary": "S.", "tags": ["a"],
        "audiences": ["shoppers", "product_vendors"], "is_members_only": True, "is_featured": True,
        "feature_key": "orders", "cta_label": None, "cta_href": None, "cta_requires": None,
        "video_url": "https://res.cloudinary.com/demo/video/upload/v1/x.mp4",
        "video_provider": "cloudinary", "video_public_id": "odos/resources/videos/x",
        "video_thumbnail_url": "https://res.cloudinary.com/demo/video/upload/v1/x.jpg",
        "video_width": 1920, "video_height": 1080, "duration_seconds": 61,
        "body": [{"type": "steps", "items": [{"title": "One", "text": "Do", "image_url": "/a.png"}]}],
    }
    created = client.post("/api/admin/resources", json=payload)
    assert created.status_code == 201, created.text
    body = created.json()
    for field in ("video_url", "video_provider", "video_public_id", "video_thumbnail_url",
                  "video_width", "video_height", "duration_seconds", "feature_key",
                  "is_members_only", "is_featured", "audiences"):
        assert body[field] == payload[field], field
    assert body["cta"] is None and body["cta_requires"] == "none"
    assert body["body"][0]["items"][0]["image_url"] == "/a.png"
    assert body["video"]["provider"] == "cloudinary"


def test_admin_categories_report_published_count(client_as, db, super_admin, make_resource):
    category = ResourceCategory(slug=f"count-{uuid.uuid4().hex[:8]}", title="Counted")
    db.add(category)
    db.flush()
    make_resource(category_id=category.id)
    make_resource(category_id=category.id, status="draft")
    rows = client_as(super_admin).get("/api/admin/resources/categories").json()
    row = next(r for r in rows if r["id"] == str(category.id))
    assert (row["count"], row["published_count"], row["resource_count"]) == (1, 1, 2)


def test_upload_signature_needs_resources_manage(client_as, rbac_admin):
    viewer = client_as(rbac_admin({"dashboard.view", "resources.view"}))
    assert viewer.post("/api/admin/resources/upload-signature").status_code == 403
    guides_only = client_as(rbac_admin({"dashboard.view", "guides.manage"}))
    assert guides_only.post("/api/admin/resources/upload-signature").status_code == 403


def test_upload_signature_signs_video_and_image_folders(monkeypatch):
    from app.services import media_service

    monkeypatch.setattr(media_service, "_require_cloudinary_configuration", lambda: None)
    monkeypatch.setattr(media_service, "_sign_cloudinary_payload", lambda payload: "sig")
    video = media_service.build_video_upload_signature("resources/videos")
    image = media_service.build_video_upload_signature("resources/images", resource_type="image")
    assert video["folder"] == "odos/resources/videos" and video["upload_url"].endswith("/video/upload")
    assert image["folder"] == "odos/resources/images" and image["upload_url"].endswith("/image/upload")


def test_admin_youtube_link_becomes_a_nocookie_embed(client_as, super_admin):
    client = client_as(super_admin)
    response = client.post(
        "/api/admin/resources",
        json={"kind": "video", "title": "A video", "summary": "Watch it.",
              "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )
    assert response.status_code == 201, response.text
    video = response.json()["video"]
    assert video["provider"] == "youtube"
    assert video["embed_url"] == "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"
    rid = response.json()["id"]
    assert client.post(f"/api/admin/resources/{rid}/publish").status_code == 200


def test_video_without_an_asset_cannot_be_published(client_as, super_admin, make_resource):
    video = make_resource(kind="video", status="draft", body=[])
    response = client_as(super_admin).post(f"/api/admin/resources/{video.id}/publish")
    assert response.status_code == 422
    [error] = response.json()["errors"]
    assert error["loc"] == ["body", "video_url"] and "video" in error["msg"]
    assert isinstance(response.json()["detail"], str)


def test_from_guide_video_creates_a_draft_reusing_the_asset(client_as, db, super_admin):
    guide = GuideVideo(
        guide_slug="first-order", title="Placing your first order", description="Step by step.",
        video_url="https://res.cloudinary.com/demo/video/upload/v1/first.mp4",
        thumbnail_url="https://res.cloudinary.com/demo/video/upload/v1/first.jpg",
        duration_seconds=95, width=1080, height=1920,
    )
    db.add(guide)
    db.flush()
    client = client_as(super_admin)
    response = client.post(f"/api/admin/resources/from-guide-video/{guide.id}")
    assert response.status_code == 201, response.text
    resource = response.json()
    assert resource["status"] == "draft" and resource["kind"] == "video"
    assert resource["guide_video_id"] == str(guide.id)
    assert resource["title"] == guide.title and resource["summary"] == guide.description
    assert resource["video"]["video_url"] == guide.video_url
    assert resource["video"]["duration_seconds"] == 95
    # It has an asset, so it can go live straight away.
    assert client.post(f"/api/admin/resources/{resource['id']}/publish").status_code == 200
    assert client.post(f"/api/admin/resources/from-guide-video/{uuid.uuid4()}").status_code == 404


def test_admin_categories_crud_and_delete_refused_when_used(client_as, super_admin, make_resource):
    client = client_as(super_admin)
    created = client.post("/api/admin/resources/categories", json={"title": "Tips for Sellers", "icon": "lightbulb"})
    assert created.status_code == 201, created.text
    category = created.json()
    assert category["slug"] == "tips-for-sellers"
    cid = category["id"]
    assert client.patch(f"/api/admin/resources/categories/{cid}", json={"is_active": False}).json()["is_active"] is False

    make_resource(category_id=uuid.UUID(cid))
    assert client.delete(f"/api/admin/resources/categories/{cid}").status_code == 409

    empty = client.post("/api/admin/resources/categories", json={"title": "Temporary"}).json()
    assert client.delete(f"/api/admin/resources/categories/{empty['id']}").json() == {"success": True}
    assert client.post("/api/admin/resources/categories/reorder", json={"ids": [cid]}).json() == {"success": True}


def test_admin_sections_validate_config(client_as, super_admin, make_resource):
    client = client_as(super_admin)
    assert client.post("/api/admin/resources/sections", json={"title": "Row", "kind": "collection"}).status_code == 422
    assert client.post(
        "/api/admin/resources/sections", json={"title": "Row", "kind": "category", "config": {}}
    ).status_code == 422
    resource = make_resource()
    created = client.post(
        "/api/admin/resources/sections",
        json={"title": "Picked", "kind": "collection", "config": {"resource_ids": [str(resource.id)]}},
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    updated = client.patch(f"/api/admin/resources/sections/{sid}", json={"is_enabled": False})
    assert updated.json()["is_enabled"] is False
    assert client.delete(f"/api/admin/resources/sections/{sid}").json() == {"success": True}


def test_admin_suggestions_list_and_update(client_as, super_admin):
    client_as(None).post("/api/resources/suggestions", json={"topic": "Explain delivery tiers"})
    client = client_as(super_admin)
    listed = client.get("/api/admin/resources/suggestions", params={"status": "new"}).json()
    row = next(item for item in listed["items"] if item["topic"] == "Explain delivery tiers")
    assert row["from_signed_in_user"] is False
    updated = client.patch(f"/api/admin/resources/suggestions/{row['id']}", json={"status": "planned"})
    assert updated.json()["status"] == "planned"
    assert client.patch(
        f"/api/admin/resources/suggestions/{row['id']}", json={"status": "bogus"}
    ).status_code == 422


def test_analytics_shape_and_aggregates(client_as, super_admin, make_resource):
    resource = make_resource()
    public = client_as(None)
    public.post(f"/api/resources/{resource.slug}/view", json={"visitor_id": "visitor-an000001"})
    public.post(f"/api/resources/{resource.slug}/feedback", json={"helpful": True, "visitor_id": "visitor-an000001"})
    public.get("/api/resources", params={"q": "analytics-no-hit-term"})

    response = client_as(super_admin).get("/api/admin/resources/analytics", params={"days": "7"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "days", "totals", "top_resources", "by_category", "by_kind", "by_audience",
        "zero_result_searches", "low_helpful", "daily",
    }
    assert set(body["totals"]) == {
        "views", "unique_viewers", "plays", "completions", "bookmarks", "helpful", "not_helpful",
    }
    assert body["totals"]["views"] >= 1 and body["totals"]["helpful"] >= 1
    assert len(body["daily"]) == 7
    assert any(t["id"] == str(resource.id) for t in body["top_resources"])
    assert any(a["audience"] == "guests" for a in body["by_audience"])
    assert {"term": "analytics-no-hit-term", "count": 1} in body["zero_result_searches"]
    assert client_as(super_admin).get(
        "/api/admin/resources/analytics", params={"days": "14"}
    ).status_code == 422


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------


def test_non_admins_cannot_reach_the_admin_desk(client_as, make_user, make_vendor):
    for user in (make_user(), make_vendor(["products"])):
        client = client_as(user)
        assert client.get("/api/admin/resources").status_code == 403
        assert client.post("/api/admin/resources", json={"kind": "guide", "title": "x"}).status_code == 403
        assert client.get("/api/admin/resources/analytics").status_code == 403
    assert client_as(None).get("/api/admin/resources").status_code == 401


def test_resources_view_reads_but_cannot_write(client_as, rbac_admin, make_resource):
    viewer = client_as(rbac_admin({"dashboard.view", "resources.view"}))
    draft = make_resource(status="draft")
    assert viewer.get("/api/admin/resources").status_code == 200
    assert viewer.get(f"/api/admin/resources/{draft.id}/preview").status_code == 200
    assert viewer.get("/api/admin/resources/analytics").status_code == 200
    assert viewer.post("/api/admin/resources", json={"kind": "guide", "title": "x"}).status_code == 403
    assert viewer.post(f"/api/admin/resources/{draft.id}/publish").status_code == 403
    assert viewer.post("/api/admin/resources/categories", json={"title": "x"}).status_code == 403


def test_resources_manage_can_write(client_as, rbac_admin):
    manager = client_as(rbac_admin({"dashboard.view", "resources.manage"}))
    assert manager.get("/api/admin/resources").status_code == 200
    assert manager.post(
        "/api/admin/resources", json={"kind": "guide", "title": "Manager made"}
    ).status_code == 201


def test_guides_permissions_alone_do_not_open_resources(client_as, rbac_admin):
    """Separate permissions by design; the seed and migration grant both
    together, so in practice every guides role also holds resources."""
    guides_only = client_as(rbac_admin({"dashboard.view", "guides.view", "guides.manage"}))
    assert guides_only.get("/api/admin/resources").status_code == 403


def test_roles_with_guides_permissions_also_hold_resources():
    from app.core.admin_permissions import PERMISSION_FEATURES
    from app.services.admin_rbac_seed import LEGACY_BAND_MODULES, RECOMMENDED_ROLES

    for band, modules in PERMISSION_FEATURES.items():
        if "guides" in modules:
            assert "resources" in modules, band
    for band, modules in LEGACY_BAND_MODULES.items():
        if "guides" in modules:
            assert "resources" in modules, band
    for spec in RECOMMENDED_ROLES:
        codes = spec["codes"]() if callable(spec["codes"]) else spec["codes"]
        if "guides.manage" in codes:
            assert {"resources.view", "resources.manage"} <= codes, spec["slug"]
