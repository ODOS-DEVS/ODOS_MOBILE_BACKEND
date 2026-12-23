"""The service-provider application must ask the same questions the product one does.

Both paths onboard the same business. `vendor_controller.submit_vendor_application` already
refused an application that named no location modes, or that travelled to the customer while
listing no areas. `/api/vendor/services/apply` applied neither rule and wrote the payload
straight to the store, so all of these were accepted with HTTP 200 and persisted:

    headline "   "                        stored verbatim as the provider's public title
    location_modes []                     a provider who never says where they work
    location_modes ["customer"], areas [] travels to the customer, names nowhere
    category_ids ["<random uuid>"]        a trade no administrator can vouch for

The wording below is copied from the product path on purpose: a vendor should meet one rule,
not two spellings of it.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.service import ProviderApplicationWrite

BASE = {
    "headline": "Home appliance repair",
    "category_ids": ["cat-1"],
    "service_areas": ["Accra"],
    "location_modes": ["customer"],
}


def _write(**overrides) -> ProviderApplicationWrite:
    return ProviderApplicationWrite(**{**BASE, **overrides})


@pytest.mark.parametrize("headline", ["   ", "\t\t", "  a  "])
def test_a_blank_or_too_short_headline_is_refused(headline):
    """`min_length=3` counts spaces, which is how "   " got through."""
    with pytest.raises(ValidationError):
        _write(headline=headline)


def test_a_valid_headline_is_stripped():
    assert _write(headline="  Appliance repair  ").headline == "Appliance repair"


def test_an_application_must_say_where_the_work_happens():
    with pytest.raises(ValidationError, match="Say where the work happens"):
        _write(location_modes=[])


@pytest.mark.parametrize("mode", ["customer", "agreed"])
def test_a_provider_who_travels_must_name_the_areas(mode):
    with pytest.raises(ValidationError, match="List the towns or areas"):
        _write(location_modes=[mode], service_areas=[])


def test_whitespace_areas_do_not_count_as_coverage():
    """"  " in a list is not an answer; it is an empty box that was tabbed through."""
    with pytest.raises(ValidationError, match="List the towns or areas"):
        _write(location_modes=["customer"], service_areas=["  ", ""])


@pytest.mark.parametrize("modes", [["provider"], ["remote"], ["provider", "remote"]])
def test_a_provider_who_does_not_travel_is_not_asked_for_areas(modes):
    """The rule must not over-reach.

    Someone working only from their own premises, or only online, has no coverage to declare.
    Demanding it would teach them to type anything, which is worse than not asking.
    """
    assert _write(location_modes=modes, service_areas=[]).service_areas == []


def test_at_least_one_trade_is_still_required():
    with pytest.raises(ValidationError):
        _write(category_ids=[])


def test_an_unknown_location_mode_is_still_refused():
    with pytest.raises(ValidationError, match="Unknown location option"):
        _write(location_modes=["teleportation"])
