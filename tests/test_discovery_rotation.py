"""The home page has to look different, without becoming arbitrary.

Every visitor saw the same products in the same order on every visit: the
cold-start ranking sorted on a quality score that does not change, and
`list_stores` ordered by `sort_order, title`, which does not change either. A
shop far enough down that list was not ranked low, it was invisible --
permanently, to everyone who only sees the home page.

These tests pin the four things the fix has to keep true at once: it varies, it
covers everyone, quality still counts, and it is stable within a bucket. The
last one is not cosmetic -- the web server-renders this and hydrates on the
client, and an order that disagreed between the two would be a hydration
mismatch.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace

from app.services.discovery_rotation_service import (
    GUARANTEED_SLOTS,
    JITTER_SPREAD,
    rotate_for_discovery,
    rotation_bucket,
    rotation_seed,
    round_robin_slice,
)

IDENTITY = lambda item: item.id  # noqa: E731
SCORE = lambda item: item.score  # noqa: E731


def _items(count: int, score=lambda index: 3.0):
    return [SimpleNamespace(id=f"i{index:03d}", score=score(index)) for index in range(count)]


def _pick(items, *, bucket: int, limit: int, viewer: str | None = None):
    return rotate_for_discovery(
        items,
        limit=limit,
        bucket=bucket,
        seed=rotation_seed(bucket, viewer),
        identity=IDENTITY,
        score=SCORE,
    )


# -- It varies -------------------------------------------------------------


def test_the_arrangement_changes_between_buckets():
    items = _items(30, lambda i: 5.0 - i * 0.1)
    orders = {tuple(x.id for x in _pick(items, bucket=b, limit=8)) for b in range(60)}
    assert len(orders) > 50, "a visitor coming back should not see the last arrangement"


def test_a_catalogue_where_everything_scores_the_same_still_varies():
    """A new marketplace has no ratings and no sales, so every score is equal.
    Sorting alone would fall back to insertion order and never move."""
    items = _items(20)
    orders = {tuple(x.id for x in _pick(items, bucket=b, limit=6)) for b in range(40)}
    assert len(orders) > 30


def test_two_shoppers_at_the_same_moment_do_not_see_one_page():
    items = _items(30, lambda i: 5.0 - i * 0.1)
    a = [x.id for x in _pick(items, bucket=7, limit=8, viewer="user-a")]
    b = [x.id for x in _pick(items, bucket=7, limit=8, viewer="user-b")]
    assert a != b


# -- It is stable where it has to be ---------------------------------------


def test_the_same_bucket_gives_the_same_answer():
    """Server render and client hydration both read one response; a reload
    inside a bucket must not reshuffle under the reader."""
    items = _items(30, lambda i: 5.0 - i * 0.1)
    first = [x.id for x in _pick(items, bucket=11, limit=8)]
    for _ in range(5):
        assert [x.id for x in _pick(items, bucket=11, limit=8)] == first


def test_adding_an_item_does_not_reshuffle_the_others():
    """Hashed per item rather than drawn from a sequential stream, so a new
    product arriving does not rearrange the whole page."""
    items = _items(20, lambda i: 5.0 - i * 0.1)
    before = [x.id for x in _pick(items, bucket=3, limit=20)]
    grown = [*items, SimpleNamespace(id="i999", score=0.05)]
    after = [x.id for x in _pick(grown, bucket=3, limit=21)]
    assert [x for x in after if x != "i999"] == before


def test_the_bucket_advances_with_time():
    early = rotation_bucket(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    later = rotation_bucket(datetime(2026, 1, 1, 12, 30, tzinfo=UTC))
    assert later > early
    assert rotation_bucket(datetime(2026, 1, 1, 12, 1, tzinfo=UTC)) == early, (
        "a minute later is the same arrangement, so a reload is not a reshuffle"
    )


# -- Everyone gets a turn --------------------------------------------------


def test_every_item_appears_even_when_the_row_is_tiny():
    """The promise to a vendor. 120 shops, 8 on screen -- all 120 are shown."""
    items = _items(120, lambda i: 5.0 - i * 0.03)
    seen: Counter[str] = Counter()
    for bucket in range(400):
        seen.update(x.id for x in _pick(items, bucket=bucket, limit=8))
    assert len(seen) == 120, f"{120 - len(seen)} shops never appeared"


def test_even_the_worst_scoring_item_is_shown():
    """Weighting alone could bury it forever; the guaranteed slots cannot."""
    items = [*_items(40, lambda i: 5.0), SimpleNamespace(id="zzz-last", score=0.0)]
    seen = set()
    for bucket in range(400):
        seen.update(x.id for x in _pick(items, bucket=bucket, limit=6))
    assert "zzz-last" in seen


def test_the_round_robin_reaches_everyone_before_repeating():
    items = _items(9)
    reached: list[str] = []
    for bucket in range(3):
        reached += [x.id for x in round_robin_slice(items, bucket=bucket, count=3, identity=IDENTITY)]
    assert sorted(reached) == sorted(x.id for x in items), "a cycle must cover the set"


def test_the_round_robin_wraps_rather_than_running_short():
    items = _items(4)
    picked = round_robin_slice(items, bucket=3, count=3, identity=IDENTITY)
    assert len(picked) == 3
    assert len({x.id for x in picked}) == 3


# -- Quality still counts --------------------------------------------------


def test_a_much_better_item_is_shown_far_more_often():
    items = [
        SimpleNamespace(id="great", score=10.0),
        *_items(30, lambda i: 1.0),
    ]
    seen: Counter[str] = Counter()
    for bucket in range(300):
        seen.update(x.id for x in _pick(items, bucket=bucket, limit=5))
    weakest = min(seen[x.id] for x in items if x.id != "great")
    assert seen["great"] > weakest * 3, "rotation must not flatten the quality signal"


def test_the_strongest_item_usually_leads():
    items = [SimpleNamespace(id="great", score=10.0), *_items(20, lambda i: 1.0)]
    leads = sum(1 for b in range(200) if _pick(items, bucket=b, limit=5)[0].id == "great")
    assert leads > 150, "the row should still open with something strong"


def test_the_jitter_cannot_invert_a_wide_gap():
    """Bounded on purpose: at this spread a clearly better item cannot lose."""
    assert JITTER_SPREAD < 0.5
    best, worst = 10.0, 1.0
    assert best * (1 - JITTER_SPREAD) > worst * (1 + JITTER_SPREAD)


# -- Edges -----------------------------------------------------------------


def test_an_empty_catalogue_returns_nothing_rather_than_raising():
    assert _pick([], bucket=1, limit=6) == []


def test_a_limit_of_zero_returns_nothing():
    assert _pick(_items(5), bucket=1, limit=0) == []


def test_asking_for_more_than_exists_returns_what_exists():
    picked = _pick(_items(3), bucket=1, limit=10)
    assert len(picked) == 3
    assert len({x.id for x in picked}) == 3, "no duplicates when slots outnumber items"


def test_a_single_item_is_returned_once():
    assert [x.id for x in _pick(_items(1), bucket=5, limit=6)] == ["i000"]


def test_guaranteed_slots_never_crowd_out_the_lead():
    """With a row of one there is no room for a turn, and the lead must win."""
    items = [SimpleNamespace(id="great", score=10.0), *_items(10, lambda i: 1.0)]
    assert GUARANTEED_SLOTS >= 1
    assert _pick(items, bucket=4, limit=1)[0].id == "great"
