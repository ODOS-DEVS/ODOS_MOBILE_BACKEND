"""Discovery needs a total and an ordering; the old endpoint could give neither.

`GET /api/services` returns a bare array and is consumed by both the website
and the app. Discovery needs two more things:

  * **a total** -- to say "15 results" honestly and to know when to stop
    paging. An array cannot carry one.
  * **an ordering** -- there was no `sort` parameter at all, so "cheapest
    first" or "best rated" were not expressible.

Rather than change a response shape that already has callers, discovery asks
`GET /api/services/search`, which returns `{items, total, has_more}`. The old
endpoint is untouched and these tests hold it that way.

`booking_count` also moves onto the summary shape. It was on the detail shape
only, so a list could not be ordered by popularity -- or label anything
popular -- without fetching every listing one at a time.
"""

from __future__ import annotations

import inspect

import pytest

from app.controllers.service_controller import (
    _filtered_services_stmt,
    _service_sort_clause,
    count_services,
    search_services,
)
from app.schemas.service import ServicePageRead, ServiceSortOption, ServiceSummaryRead

def _as_sql(sort: str | None) -> str:
    """A sort clause rendered as SQL.

    SQLAlchemy expressions do not compare with `==` -- that builds another
    expression rather than answering a question -- and `str()` on a tuple of
    them gives object reprs. Compiling each element is what makes an ordering
    something a test can actually assert on.
    """
    return " , ".join(str(element.compile()) for element in _service_sort_clause(sort))


FILTERS = (
    "query",
    "category_id",
    "store_id",
    "city",
    "min_price",
    "max_price",
    "min_rating",
    "location_mode",
    "booking_type",
)


def test_the_page_carries_a_total_and_whether_more_exist():
    assert set(ServicePageRead.model_fields) == {"items", "total", "has_more"}


def test_a_card_can_say_how_popular_a_listing_is():
    assert "booking_count" in ServiceSummaryRead.model_fields


def test_the_old_endpoint_still_returns_a_bare_list():
    """The website and the app both consume the array shape."""
    assert inspect.signature(search_services).return_annotation == "list[Service]"


@pytest.mark.parametrize("option", list(ServiceSortOption))
def test_every_offered_sort_produces_an_ordering(option):
    clause = _service_sort_clause(option.value)
    assert clause, f"{option.value} orders by nothing"


def test_an_unknown_sort_falls_back_rather_than_failing():
    """A stale client sending a sort we have retired should still get a list."""
    assert _as_sql("no_such_sort") == _as_sql("relevance")
    assert _as_sql(None) == _as_sql("relevance")
    assert _as_sql("  RATING  ") == _as_sql("rating")


def test_relevance_leads_with_quality_not_recency():
    """A directory ordered by upload date puts the least-proven listing first."""
    rendered = _as_sql("relevance")
    assert "rating" in rendered
    assert "created_at" not in rendered


def test_cheapest_first_and_dearest_first_are_opposites():
    assert _as_sql("price_low") != _as_sql("price_high")
    assert "base_price ASC" in _as_sql("price_low")
    assert "base_price DESC" in _as_sql("price_high")


def test_the_list_and_the_count_apply_the_same_filters():
    """Two where-clauses is how a result list says 12 and the count says 14."""
    for name in FILTERS:
        assert name in inspect.signature(search_services).parameters
        assert name in inspect.signature(count_services).parameters
        assert name in inspect.signature(_filtered_services_stmt).parameters


def test_only_the_list_takes_paging_and_ordering():
    """A count that honoured limit would answer at most `limit`, which is the
    one number it must never be."""
    count_params = inspect.signature(count_services).parameters
    for name in ("limit", "offset", "sort"):
        assert name not in count_params, f"count_services takes {name}"
    assert "sort" in inspect.signature(search_services).parameters


def test_counting_strips_the_ordering_and_the_eager_loads():
    """Ordering a count is wasted work, and a count needs no images."""
    source = inspect.getsource(count_services)
    assert "order_by(None)" in source
    assert "options()" in source


def test_the_search_route_is_declared_before_the_detail_route():
    """FastAPI matches in definition order: `/search` after `/{service_id}`
    would be read as a service whose id is "search"."""
    from pathlib import Path

    source = Path("app/routes/services.py").read_text()
    assert source.index('@router.get("/search"') < source.index('"/{service_id}"')
