"""What ODOS will accept as a password, in one place.

Both the signup schema and the reset schema validate through here, so the two
cannot drift -- which they already had: signup allowed eight characters and
said so, the website asked for twelve, and nothing anywhere refused
"password1234".

The rules are deliberately short. Length is the only property that reliably
resists an offline guess; character-class requirements mostly produce
`Password1!`, a shape attackers try early, and they push people towards
patterns they then reuse everywhere. So: a real minimum length, a refusal of
the passwords tried first, and nothing else.

Keep `PASSWORD_MIN` in step with `libs/password.ts` on the website and the
signup and reset screens in the mobile app. A client that promises eight and
a server that demands twelve is a form that fails after it is filled in.
"""

from __future__ import annotations

#: Bcrypt silently truncates beyond 72 bytes, so a longer password is one the
#: user cannot reliably reproduce. This is the algorithm's limit, not a choice.
PASSWORD_MAX_BYTES = 72

PASSWORD_MIN = 12

#: The shapes credential-stuffing lists are built from. Not a breach corpus --
#: that wants a real dataset and a bloom filter -- but it catches what people
#: type when they are not really choosing.
_WEAK_PREFIXES = (
    "password",
    "passw0rd",
    "letmein",
    "welcome",
    "qwerty",
    "iloveyou",
    "admin123",
    "odos",
    "ghana123",
    "football",
    "monkey12",
    "1234567890",
    "abc123",
)


class PasswordRejected(ValueError):
    """Raised with a message intended to be shown to the person typing."""


def validate_password(value: str) -> str:
    """Return the password unchanged, or raise with a reason worth reading."""
    if len(value.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise PasswordRejected(
            f"Passwords must be {PASSWORD_MAX_BYTES} characters or fewer."
        )

    if len(value) < PASSWORD_MIN:
        raise PasswordRejected(
            f"Passwords must be at least {PASSWORD_MIN} characters."
        )

    lowered = value.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _WEAK_PREFIXES):
        raise PasswordRejected(
            "That password is one of the first an attacker tries. Please pick another."
        )

    # "aaaaaaaaaaaa" clears the length bar and is worth nothing.
    if len(set(value)) <= 3:
        raise PasswordRejected("That password repeats too few characters. Please pick another.")

    return value
