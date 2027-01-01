"""Ghana's sixteen administrative regions, and reading a typed region as one.

The web and mobile clients offer exactly these names (`web_odos/libs/
ghana-locations.ts`, `odos-mobile-expo/utils/ghanaLocations.ts`). The API used
to accept any text, so an order could be addressed to "Lagos" and delivery
rules keyed on the region could not trust it.
"""

from __future__ import annotations

import re

GHANA_REGIONS: tuple[str, ...] = (
    "Ahafo",
    "Ashanti",
    "Bono",
    "Bono East",
    "Central",
    "Eastern",
    "Greater Accra",
    "North East",
    "Northern",
    "Oti",
    "Savannah",
    "Upper East",
    "Upper West",
    "Volta",
    "Western",
    "Western North",
)

UNKNOWN_REGION_MESSAGE = (
    "Choose one of Ghana's 16 regions (for example Greater Accra or Ashanti)."
)


def normalise_place(value: str | None) -> str:
    """Lower case, hyphens as spaces, runs of whitespace collapsed."""
    return re.sub(r"\s+", " ", (value or "").replace("-", " ")).strip().lower()


def _region_key(value: str | None) -> str:
    key = normalise_place(value)
    # "Greater Accra Region" is how many people write it.
    return key[: -len(" region")] if key.endswith(" region") else key


_BY_KEY = {_region_key(name): name for name in GHANA_REGIONS}


def canonical_region(value: str | None) -> str | None:
    """The region's proper name, or None when it is not one of Ghana's 16."""
    return _BY_KEY.get(_region_key(value))


def require_ghana_region(value: str | None) -> str | None:
    """Pydantic helper: None stays None, anything else must be a real region."""
    if value is None:
        return None
    canonical = canonical_region(value)
    if canonical is None:
        raise ValueError(UNKNOWN_REGION_MESSAGE)
    return canonical


#: South, north, west and east edges, with a little room past the border.
_SOUTH, _NORTH, _WEST, _EAST = 4.6, 11.3, -3.4, 1.4


def is_in_ghana(latitude: float, longitude: float) -> bool:
    return _SOUTH <= latitude <= _NORTH and _WEST <= longitude <= _EAST


def require_pin_in_ghana(latitude: float, longitude: float) -> None:
    """Pydantic helper: a pin abroad is a phone that isn't at the address, and
    would send a rider nowhere."""
    if not is_in_ghana(latitude, longitude):
        raise ValueError("That pin is outside Ghana. Move it to the delivery address.")
