"""An address the way people here say it: what it is near, with a street only if there is one."""

from __future__ import annotations

_WHERE_WORDS = (
    "near", "opposite", "behind", "next", "beside", "before", "after", "inside",
    "in", "at", "close", "around", "along", "off", "by", "across", "between", "under", "adjacent", "directly", "just",
)

#: In words. More than this is a sentence and not the name of a place.
_LONGEST_NAME = 5


def near_words(landmark: str) -> str:
    """ "Melcom" is "Near Melcom"; "behind Melcom" already says where, and a whole
    sentence, as some older addresses have, is left as it was written."""
    text = landmark.strip()
    words = text.split()
    if len(words) > _LONGEST_NAME or words[0].lower().strip(",") in _WHERE_WORDS:
        return text[0].upper() + text[1:]
    return f"Near {text}"


def fill_street(data: object, street: str, landmark: str) -> object:
    """Where there is no street, what the place is near stands in for it, so an
    app or a shop that only knows about streets still says where to go."""
    if not isinstance(data, dict):
        return data
    typed, near = data.get(street), data.get(landmark)
    if (isinstance(typed, str) and typed.strip()) or not (isinstance(near, str) and near.strip()):
        return data
    return {**data, street: near_words(near)[:255]}


def spoken_line(
    *, street: str | None, house_number: str | None, landmark: str | None, area: str | None, gps_code: str | None
) -> str:
    """Everything that finds the door short of the town, said once each."""
    near = near_words(landmark) if landmark and landmark.strip() else ""
    road = (street or "").strip()
    if road.lower() in near.lower():
        road = ""
    number = (house_number or "").strip()
    # Many type the number into the street as well.
    if number and not f"{road.lower()} ".replace(",", " ").startswith(f"{number.lower()} "):
        road = f"{number} {road}" if road else f"House {number}"
    parts = [near, road, (area or "").strip(), f"GhanaPost {gps_code}" if gps_code else ""]
    return ", ".join(part for part in parts if part)


def clean_gps_code(value: str | None) -> str | None:
    cleaned = "".join((value or "").split()).upper()
    if not cleaned:
        return None
    if len(cleaned) < 4 or not all(char.isascii() and (char.isalnum() or char == "-") for char in cleaned):
        raise ValueError("Enter a valid GhanaPost GPS code.")
    return cleaned
