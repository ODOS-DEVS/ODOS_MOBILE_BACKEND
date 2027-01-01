"""A town or area typed by hand. No list of towns is ever complete, so any name
is welcome, but it is read by shops and riders and must not carry anything else."""

from __future__ import annotations

import unicodedata

from app.core.person_name import clean_person_name, holds_a_link

PLACE_NAME_MESSAGE = "Enter the name of your town, using letters and numbers only."

#: What names of places are written with: Teshie-Nungua, Ada (Foah), St. John's, Community 18/19.
_MARKS = frozenset(" '’‘`.,-–/&()")


def _in_a_name(char: str) -> bool:
    return char in _MARKS or unicodedata.category(char)[0] in "LMN"


def clean_place_name(value: str) -> str:
    """The name tidied, or a ValueError saying what is wrong with it."""
    name = clean_person_name(value)
    if (
        sum(char.isalpha() for char in name) < 2
        or not all(_in_a_name(char) for char in name)
        or holds_a_link(name)
    ):
        raise ValueError(PLACE_NAME_MESSAGE)
    return name


def refuse_link(value: str) -> str:
    """For an area, written in people's own way, and for an order, where a town
    saved long ago must not stop someone paying: tidied, and only links refused."""
    text = clean_person_name(value)
    if not text or holds_a_link(text):
        raise ValueError("Write the name of the place, without a link.")
    return text
