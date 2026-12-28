"""What ODOS will accept as a password, in one place.

Both the signup schema and the reset schema validate through here, so the two
cannot drift -- which they already had: signup allowed eight characters and
said so, the website asked for twelve, and nothing anywhere refused
"password1234".

The floor is eight characters, but a short password has to earn it.

Length is the property that most reliably resists an offline guess, so the
ideal rule really is "make it long and we will not nag you". Eight characters
with no further requirement is not defensible, though: it is a keyspace a
commodity GPU chews through, and `ghanaboy` would sail past a bare length
check. So the rule is conditional rather than uniform:

  * under 12 characters -> all four character classes, and at least five
    distinct characters. A short password must be dense.
  * 12 or more          -> length is doing the work; no composition rules, so
    a passphrase stays easy to type and easy to remember.

That shape is deliberate. A flat complexity requirement at every length is
what produces `Password1!` -- a predictable form attackers try early -- and
punishes the long passphrase that is genuinely stronger. Tying complexity to
shortness asks for entropy only where it is actually missing.

Keep `PASSWORD_MIN` in step with the clients, all of which state the rule
before a round trip:
  * `web_odos/libs/password.ts`
  * `odos-mobile-expo/app/(root)/(auth)/signup.tsx`
  * `odos-mobile-expo/app/(root)/(auth)/createpassword.tsx`
  * `ODOS_ADMIN/src/pages/AcceptInvitationPage.tsx`
A client that promises eight and a server that demands twelve is a form that
fails after it is filled in.
"""

from __future__ import annotations

#: Bcrypt silently truncates beyond 72 bytes, so a longer password is one the
#: user cannot reliably reproduce. This is the algorithm's limit, not a choice.
PASSWORD_MAX_BYTES = 72

PASSWORD_MIN = 8

#: At or above this length, composition rules are dropped: length alone is doing
#: the work and a passphrase should not have to carry a symbol to qualify.
PASSWORD_PASSPHRASE_LENGTH = 12

#: Minimum distinct characters for a password shorter than the passphrase
#: threshold. `Aa1!Aa1!` has all four classes and only four distinct characters
#: -- an eight-character password built from a repeated four-character unit is
#: a four-character password wearing a disguise.
PASSWORD_MIN_DISTINCT_SHORT = 5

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


def _character_classes(value: str) -> dict[str, bool]:
    """Which of the four classes appear, keyed by how to describe the absence.

    "Symbol" is anything that is not a letter or a digit, including a space, so
    the definition needs no table to maintain and accepts the whole keyboard --
    including characters outside ASCII, which a Ghanaian keyboard may well
    produce.
    """
    return {
        "a lower-case letter": any(c.islower() for c in value),
        "a capital letter": any(c.isupper() for c in value),
        "a number": any(c.isdigit() for c in value),
        "a symbol": any(not c.isalnum() for c in value),
    }


def _join_plainly(items: list[str]) -> str:
    """"a, b and c" -- the message is read by the person typing, not a machine."""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"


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

    # Everything below applies only to passwords short enough to need the help.
    if len(value) >= PASSWORD_PASSPHRASE_LENGTH:
        return value

    missing = [name for name, present in _character_classes(value).items() if not present]
    if missing:
        raise PasswordRejected(
            f"Passwords under {PASSWORD_PASSPHRASE_LENGTH} characters need "
            f"{_join_plainly(missing)}. A longer password does not need any of these."
        )

    if len(set(value)) < PASSWORD_MIN_DISTINCT_SHORT:
        raise PasswordRejected(
            "That password repeats too few characters. Please pick another, "
            f"or use {PASSWORD_PASSPHRASE_LENGTH} characters or more."
        )

    return value
