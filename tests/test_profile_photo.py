"""A profile photo is uploaded, replaced and removed by its owner only."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from app.controllers import auth_controller
from app.controllers.auth_controller import set_profile_photo, update_user_profile
from app.schemas.user import UserUpdate
from app.services import profile_photo_service
from app.services.account_deletion_service import delete_account, deletion_blockers

BASE = "https://media.example.com/odos/users/avatars/"


@pytest.fixture
def removed(monkeypatch):
    gone: list[str] = []
    monkeypatch.setattr(profile_photo_service, "remove_media_file", gone.append)
    return gone


def _with_photo(db, make_user, name="old.webp"):
    user = make_user()
    user.avatar_url = BASE + name
    db.flush()
    return user


def test_a_new_photo_replaces_the_old_one(db, make_user, removed, monkeypatch):
    async def stored(_upload, folder):
        assert folder == "users/avatars"
        return BASE + "new.webp"

    monkeypatch.setattr(auth_controller, "save_image_upload", stored)
    user = _with_photo(db, make_user)
    asyncio.run(set_profile_photo(db, user, None))
    assert user.avatar_url == BASE + "new.webp"
    assert removed == [BASE + "old.webp"]


def test_an_address_cannot_be_set_directly(db, make_user, removed):
    user = _with_photo(db, make_user)
    with pytest.raises(HTTPException) as refused:
        update_user_profile(db, user, UserUpdate(avatar_url="https://tracker.example/x.png"))
    assert refused.value.status_code == 400
    assert user.avatar_url == BASE + "old.webp"
    assert removed == []


def test_saving_the_profile_with_the_same_photo_is_fine(db, make_user, removed):
    user = _with_photo(db, make_user)
    update_user_profile(db, user, UserUpdate(avatar_url=user.avatar_url, city="Tema"))
    assert user.city == "Tema"
    assert removed == []


def test_taking_it_off_deletes_the_file(db, make_user, removed):
    user = _with_photo(db, make_user)
    update_user_profile(db, user, UserUpdate(avatar_url=None))
    assert user.avatar_url is None
    assert removed == [BASE + "old.webp"]


def test_somebody_elses_picture_is_never_deleted(db, make_user, removed):
    _with_photo(db, make_user, "shared.webp")
    other = _with_photo(db, make_user, "shared.webp")
    update_user_profile(db, other, UserUpdate(avatar_url=None))
    other.avatar_url = "https://media.example.com/odos/products/shoe.webp"
    db.flush()
    update_user_profile(db, other, UserUpdate(avatar_url=None))
    assert removed == []


def test_deleting_the_account_deletes_the_photo(db, make_user, removed):
    user = _with_photo(db, make_user)
    delete_account(db, user)
    assert removed == [BASE + "old.webp"]


def test_one_order_reads_as_one_order(db, make_user, make_order):
    user = make_user()
    make_order(user=user).status = "processing"
    db.flush()
    assert deletion_blockers(db, user) == [
        "You have an order still in progress. It needs to arrive or be cancelled first."
    ]
