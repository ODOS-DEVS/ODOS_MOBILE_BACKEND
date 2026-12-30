"""A person's name, as it may be stored and put in front of other people."""

import re
import unicodedata

#: The name goes into the greeting of the code email, and anyone can have that
#: email sent to a stranger's address, so it must not be able to carry a link.
_LINK = re.compile(
    r"://|\bwww\.|[<>]|\w{2,}\.(?:com|net|org|info|xyz|io|app|link|site|online|shop|gh|ly)\b",
    re.IGNORECASE,
)


def clean_person_name(value: str) -> str:
    """Line breaks and invisible characters out, single spaces between words."""
    kept = (
        " " if char.isspace() else char
        for char in value
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    return " ".join("".join(kept).split())


def holds_a_link(value: str) -> bool:
    return bool(_LINK.search(value))
