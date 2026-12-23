"""The eight-character floor, and what a short password has to carry.

The minimum moved from 12 to 8 as a product decision. Eight characters with no further
requirement is not defensible — `ghanaboy` would pass a bare length check — so the rule is
conditional: under `PASSWORD_PASSPHRASE_LENGTH` a password needs all four character classes
and five distinct characters; at or above it, length alone qualifies and a passphrase needs no
symbol.

These tests exist so the floor cannot be lowered again without the composition rules that make
it safe, and so the passphrase exemption cannot be removed by someone "tidying up".
"""

from __future__ import annotations

import pytest

from app.core.password_policy import (
    PASSWORD_MIN,
    PASSWORD_PASSPHRASE_LENGTH,
    PasswordRejected,
    validate_password,
)


def test_the_floor_is_eight():
    assert PASSWORD_MIN == 8


@pytest.mark.parametrize("password", ["Qa7#tLp2", "Kw4me$Ad", "7bR!zQm3"])
def test_eight_characters_with_all_four_classes_is_accepted(password):
    assert len(password) == PASSWORD_MIN
    assert validate_password(password) == password


@pytest.mark.parametrize(
    ("password", "missing"),
    [
        ("qa7#tlp2", "a capital letter"),
        ("QA7#TLP2", "a lower-case letter"),
        ("Qa#tLpab", "a number"),
        ("Qa7tLpab", "a symbol"),
    ],
)
def test_a_short_password_missing_a_class_is_refused_and_told_which(password, missing):
    """The message has to name the missing class -- "invalid password" sends people guessing."""
    with pytest.raises(PasswordRejected) as exc:
        validate_password(password)
    assert missing in str(exc.value)


def test_seven_characters_is_refused_however_dense():
    with pytest.raises(PasswordRejected, match="at least 8"):
        validate_password("Qa7#tLp")


def test_all_four_classes_cannot_rescue_a_repeated_unit():
    """`Aa1!Aa1!` is a four-character password wearing a disguise."""
    with pytest.raises(PasswordRejected, match="repeats too few"):
        validate_password("Aa1!Aa1!")


@pytest.mark.parametrize(
    "password",
    ["correct horse battery", "the quick brown fox", "anitasumsaheadofyou"],
)
def test_a_long_passphrase_needs_no_symbol_digit_or_capital(password):
    """The exemption is the point: a flat complexity rule produces `Password1!`.

    Each of these is longer and more unpredictable than any eight-character password the
    composition rules would accept, so demanding a symbol of them buys nothing.
    """
    assert len(password) >= PASSWORD_PASSPHRASE_LENGTH
    assert validate_password(password) == password


def test_the_blocklist_still_applies_at_every_length():
    for password in ("password1234", "odos12345678", "Qwerty#1"):
        with pytest.raises(PasswordRejected):
            validate_password(password)
