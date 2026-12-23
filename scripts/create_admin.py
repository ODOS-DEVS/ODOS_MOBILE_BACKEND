"""Create (or promote) an admin account.

No migration seeds a user, so after a full database reset there is nobody who
can sign in — including to the admin dashboard that would show whether the
reset worked. This is the way back in.

Safe to re-run. Given an email that already exists, it promotes that account
to admin and resets its password rather than failing on the unique
constraint, which is what you want when locked out of an account you own.

Usage:
    ADMIN_EMAIL=you@example.com ADMIN_PASSWORD='...' \\
    ADMIN_NAME='Your Name' \\
    .venv/bin/python scripts/create_admin.py

Run it inside the deployed container, where DATABASE_URL already points at
production. The password is read from the environment and never written to
the database in plaintext or echoed back.
"""

from __future__ import annotations

import os
import sys
import uuid

# Run from anywhere: `python scripts/x.py` puts scripts/ on sys.path, not the
# project root, so `import app` fails with ModuleNotFoundError. Adding the
# parent directory here means the script works without the caller having to
# remember PYTHONPATH.

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import UTC, datetime

import sqlalchemy as sa
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.core.admin_permissions import AdminPermissionLevel
from app.core.security import hash_password
from app.models import User, UserRole, VendorStatus

#: The SAME validator `UserLogin.email` uses, deliberately, so this script cannot
#: mint an account the login endpoint will then refuse.
#:
#: It could: this script wrote `admin@odos.test` happily, and the login call came
#: back "value is not a valid email address: The part after the @-sign is a
#: special-use or reserved name that cannot be used with email". An account that
#: exists and cannot be used is worse than a refusal, because the failure shows up
#: later and somewhere else -- and this is the script you reach for when locked out.
#:
#: Reusing EmailStr rather than a regex means the two can never drift apart.
_EMAIL = TypeAdapter(EmailStr)


def main() -> int:
    email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD") or ""
    full_name = (os.environ.get("ADMIN_NAME") or "ODOS Admin").strip()

    if not email or not password:
        print("ADMIN_EMAIL and ADMIN_PASSWORD are required.", file=sys.stderr)
        return 2

    try:
        _EMAIL.validate_python(email)
    except ValidationError as exc:
        reason = exc.errors()[0].get("msg", "invalid address")
        print(f"ADMIN_EMAIL is not an address this API will accept: {reason}", file=sys.stderr)
        # Named explicitly because the rule is not guessable and .test/.local are
        # exactly what someone reaches for when inventing a local address.
        print(
            "\nReserved domains are refused: .test, .local, localhost and similar.\n"
            "For local development use something like admin@local.odos.market.",
            file=sys.stderr,
        )
        return 2
    if len(password) < 10:
        print("Use a password of at least 10 characters.", file=sys.stderr)
        return 2

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 2
    # The app pins psycopg3; a bare postgresql:// URL would select psycopg2.
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)

    engine = sa.create_engine(database_url, future=True)
    with Session(engine) as db:
        existing = db.scalar(sa.select(User).where(sa.func.lower(User.email) == email))

        if existing:
            existing.role = UserRole.ADMIN
            # Bootstrap admins are super admins.
            #
            # A NULL band resolves to the plain ADMIN level, whose feature set
            # deliberately excludes "staff" — so an account created here could
            # log in, see the dashboard, and then be refused the one screen
            # that grants anyone else access. For the account that exists to
            # recover a locked-out system, that is the wrong default.
            existing.admin_permission = AdminPermissionLevel.SUPER_ADMIN.value
            existing.hashed_password = hash_password(password)
            existing.is_active = True
            existing.is_verified = True
            # Invalidate any token minted before this reset: if the account
            # was locked because someone else held a session, promoting it
            # without bumping this would leave that session valid.
            existing.token_version = (existing.token_version or 0) + 1
            existing.updated_at = datetime.now(UTC)
            db.commit()
            print(f"Promoted existing account to admin: {email}")
            return 0

        db.add(
            User(
                id=uuid.uuid4(),
                full_name=full_name,
                email=email,
                hashed_password=hash_password(password),
                role=UserRole.ADMIN,
                admin_permission=AdminPermissionLevel.SUPER_ADMIN.value,
                vendor_status=VendorStatus.NONE,
                is_active=True,
                is_verified=True,
                phone_verified=False,
                token_version=0,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()
        print(f"Created admin: {email}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
