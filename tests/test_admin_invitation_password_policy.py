"""An administrator's password must meet the same policy as a shopper's.

`InvitationAccept` enforced only `Field(min_length=12, max_length=128)` and never called
`validate_password`, so the most privileged account type on the platform had the weakest
password rules. Found by accepting a real invitation with `odos12345678` — HTTP 201, and the
new administrator could sign in — while the identical password on /api/auth/signup is refused
with "That password is one of the first an attacker tries."

These tests pin the two paths together. If someone adds another account-creation route, the
first test here is the one that should be copied.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.password_policy import PASSWORD_MAX_BYTES, PASSWORD_MIN
from app.schemas.admin_rbac import InvitationAccept
from app.schemas.user import UserCreate

TOKEN = "t" * 32


def _accept(password: str) -> InvitationAccept:
    return InvitationAccept(token=TOKEN, password=password)


def _signup(password: str) -> UserCreate:
    return UserCreate(full_name="Test Person", email="person@example.com", password=password)


#: One from each rule in `_WEAK_PREFIXES` plus the repeated-character rule. `odos12345678` is
#: the exact value that got through.
@pytest.mark.parametrize(
    "password",
    ["odos12345678", "password1234", "qwerty123456", "letmein12345", "aaaaaaaaaaaa"],
)
def test_the_invitation_refuses_what_signup_refuses(password):
    """Whatever signup rejects, accepting an invitation must reject too."""
    with pytest.raises(ValidationError):
        _signup(password)
    with pytest.raises(ValidationError):
        _accept(password)


def test_a_compliant_password_is_still_accepted():
    """The fix must not lock legitimate invitees out."""
    assert _accept("QaTesting#2026").password == "QaTesting#2026"


def test_the_length_floor_matches_the_policy():
    with pytest.raises(ValidationError):
        _accept("a" * (PASSWORD_MIN - 1))


def test_the_ceiling_does_not_exceed_what_bcrypt_can_represent():
    """A password longer than 72 bytes is one the user cannot reliably reproduce.

    bcrypt truncates there, so accepting 128 characters meant everything past 72 was
    decoration — and two different passwords could open the same account.
    """
    field = InvitationAccept.model_fields["password"]
    ceilings = [m.max_length for m in field.metadata if hasattr(m, "max_length")]
    assert ceilings == [PASSWORD_MAX_BYTES]

    with pytest.raises(ValidationError):
        _accept("Qa#" + "x" * PASSWORD_MAX_BYTES)
