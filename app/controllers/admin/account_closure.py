"""Closing a vendor's account, shop and all.

A vendor leaving — or being removed — used to need two separate actions that an
admin had to remember to do in the right order, and nothing tied them together.
A shop could outlive its owner's account, still listed, with nobody able to sign
in and run it.

Super admin only. Deleting an account is irreversible for the person it belongs
to, and it closes a business with it.
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Store, User
from app.services.account_deletion_service import delete_account, deletion_blockers
from app.services.store_lifecycle_service import LifecycleRefusal, delete_store, is_deleted


def close_vendor_account(db: Session, admin: User, user_id: uuid.UUID) -> dict[str, object]:
    """Delete an account and close every shop it owns, in one action.

    The blockers are the same ones a person deleting their own account must
    clear: no orders still in flight, no money owed either way. An admin does
    not get to skip them. A shop with an undelivered order or an unpaid balance
    has obligations that outlive whoever is asking, and deleting the account
    would strand a shopper or keep money that is not ODOS's.
    """
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    if target.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot delete your own account from here.",
        )

    blockers = deletion_blockers(db, target)
    if blockers:
        # All of them at once: fixing one at a time, with a new refusal each
        # round, is how an admin gives up halfway.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": "This account cannot be closed yet.", "blockers": blockers},
        )

    stores = list(db.scalars(select(Store).where(Store.vendor_user_id == target.id)).all())
    closed: list[str] = []
    for store in stores:
        if is_deleted(store):
            continue
        try:
            delete_store(db, store, actor=admin)
            closed.append(store.id)
        except LifecycleRefusal:
            # Already gone. Not a reason to abandon the account closure.
            continue

    delete_account(db, target)
    db.commit()

    return {
        "user_id": str(target.id),
        "stores_closed": closed,
        "message": "Account closed and shops taken off the site.",
    }
