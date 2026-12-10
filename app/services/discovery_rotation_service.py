"""Making the home page different from last time, fairly.

Two problems, one cause. Every shopper saw the same products in the same order
on every visit, because the cold-start ranking sorts on a quality score that
does not change -- and `list_stores` orders by `sort_order, title`, which never
changes either. A shop late in that order was not merely ranked low; it was
invisible, permanently, to everyone who only ever sees the home page.

The fix is not a shuffle. A shuffle throws away the quality signal, and
independent random picks still let a shop go unseen for weeks by bad luck. This
rotates instead:

  * **Weighted jitter.** Each item's score is multiplied by a deterministic
    hash in a bounded range, so a strong item usually stays near the top while
    the middle of the pack genuinely reorders. Good shops surface more often;
    nobody is pinned.

  * **Guaranteed slots.** A few positions are filled by strict round robin over
    the whole eligible set, indexed by the rotation bucket. That is what makes
    the promise real: every shop appears, on a schedule, however new or
    low-scoring it is. Weighting alone could never promise that.

  * **A bucketed seed.** Stable inside a bucket, different across them. Stable
    matters more than it sounds: the web renders this on the server and hydrates
    on the client, and an order that disagreed between the two would be a
    hydration mismatch. Both read one API response, so both see one order.

Signed-in shoppers with history do not come through here -- they get
`recommendation_service`, which is about them. This is what to show someone we
know nothing about yet, and it is the majority of visits to a young
marketplace.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import TypeVar

T = TypeVar("T")

#: How long an arrangement holds. Short enough that coming back later looks
#: different, long enough that a reload is not a reshuffle under the reader --
#: and long enough for the response cache in front of this to be worth having.
ROTATION_BUCKET_MINUTES = 10

#: How far a hash may move an item, as a multiplier on its score. At 0.45 a
#: clearly better item still usually wins, while items within roughly a third
#: of each other trade places freely. Wider than this and quality stops
#: meaning anything; narrower and the page looks identical.
JITTER_SPREAD = 0.45

#: Positions handed to strict round robin rather than to score. Two out of a
#: typical row of six: enough that every shop gets its turn within a cycle,
#: few enough that the row still looks curated rather than arbitrary.
GUARANTEED_SLOTS = 2


def rotation_bucket(now: datetime | None = None, *, minutes: int = ROTATION_BUCKET_MINUTES) -> int:
    """Which arrangement period we are in.

    Floor division on epoch minutes, so every server computes the same bucket
    without coordinating -- there is no shared cursor to drift.
    """
    moment = now or datetime.now(UTC)
    return int(moment.timestamp() // (minutes * 60))


def rotation_seed(bucket: int, viewer_key: str | None = None) -> int:
    """The seed for one arrangement.

    `viewer_key` mixes a signed-in shopper's id in, so two people looking at a
    cold home page at the same moment do not see an identical one. Left out for
    anonymous visitors, who have nothing stable to key on -- they get the
    bucket's arrangement, which is the same for everyone and still changes.
    """
    basis = f"{bucket}:{viewer_key or ''}"
    digest = hashlib.sha256(basis.encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _jitter(seed: int, identity: str) -> float:
    """A stable multiplier in `[1 - JITTER_SPREAD, 1 + JITTER_SPREAD]`.

    Hashed rather than drawn from a random stream so the result depends only on
    the seed and the item -- adding or removing one item cannot reshuffle the
    others, which a sequential PRNG would do.
    """
    digest = hashlib.sha256(f"{seed}:{identity}".encode()).digest()
    # 16 bits is plenty of resolution here and keeps the arithmetic small.
    unit = int.from_bytes(digest[:2], "big") / 0xFFFF
    return 1.0 - JITTER_SPREAD + (unit * 2 * JITTER_SPREAD)


def jittered_order(
    items: Sequence[T],
    *,
    seed: int,
    identity: Callable[[T], str],
    score: Callable[[T], float],
) -> list[T]:
    """Quality order, loosened by the seed.

    Ties break on the identity hash rather than on list position, so a catalogue
    where everything scores the same -- a brand new marketplace, which is the
    case here -- still reorders instead of falling back to insertion order.
    """
    return sorted(
        items,
        key=lambda item: (
            max(score(item), 0.0) * _jitter(seed, identity(item)),
            _jitter(seed + 1, identity(item)),
        ),
        reverse=True,
    )


def round_robin_slice(
    items: Sequence[T],
    *,
    bucket: int,
    count: int,
    identity: Callable[[T], str],
) -> list[T]:
    """`count` items whose turn it is, by bucket.

    Ordered by identity, not by score, so the cursor walks a stable list and
    every item is reached before any is repeated. Ordering by score would let a
    re-rank skip someone entirely, which is the thing this exists to prevent.
    """
    if not items or count <= 0:
        return []

    ordered = sorted(items, key=identity)
    start = (bucket * count) % len(ordered)
    # Wraps, so a cycle never ends early on a short list.
    return [ordered[(start + offset) % len(ordered)] for offset in range(min(count, len(ordered)))]


def rotate_for_discovery(
    items: Sequence[T],
    *,
    limit: int,
    bucket: int,
    seed: int,
    identity: Callable[[T], str],
    score: Callable[[T], float],
    guaranteed: int = GUARANTEED_SLOTS,
) -> list[T]:
    """What to show, this bucket.

    Guaranteed slots are filled first and placed after the opening position, so
    the row still leads with something strong while the turn-takers sit where
    they will actually be seen rather than at the end of a scroll.
    """
    if not items:
        return []

    ranked = jittered_order(items, seed=seed, identity=identity, score=score)
    if limit <= 0:
        return []

    turns = round_robin_slice(
        items,
        bucket=bucket,
        count=min(guaranteed, max(limit - 1, 0)),
        identity=identity,
    )

    chosen: list[T] = []
    seen: set[str] = set()

    def take(item: T) -> None:
        key = identity(item)
        if key not in seen and len(chosen) < limit:
            seen.add(key)
            chosen.append(item)

    # Lead with the best of this arrangement.
    take(ranked[0])
    for item in turns:
        take(item)
    for item in ranked:
        take(item)

    return chosen
