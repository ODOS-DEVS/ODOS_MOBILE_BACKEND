"""Taking a person's old profile photo out of storage."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User
from app.services.media_service import remove_media_file

logger = logging.getLogger(__name__)

PROFILE_PHOTO_FOLDER = "users/avatars"


def remove_profile_photo(db: Session, url: str | None) -> None:
    """Destroy a photo nobody uses any more. Never fails the request behind it.

    Only files from the profile photo folder, and only when no other account
    shows the same one: `avatar_url` could once be set to any address, so it may
    name somebody else's picture.
    """
    if not url or f"/{PROFILE_PHOTO_FOLDER}/" not in url:
        return
    if db.scalar(select(User.id).where(User.avatar_url == url).limit(1)) is not None:
        return
    try:
        remove_media_file(url)
    except Exception:
        logger.warning("Old profile photo was not removed", exc_info=True)
