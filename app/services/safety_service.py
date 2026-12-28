"""Who has blocked whom, and the rule every message between two people passes."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.orm import Session

from app.models import UserBlock


@dataclass(frozen=True)
class BlockState:
    """What one side may know. `my_block_id` is only ever the viewer's own."""

    can_message: bool = True
    my_block_id: uuid.UUID | None = None


OPEN = BlockState()


def block_states(
    db: Session, viewer_id: uuid.UUID, other_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, BlockState]:
    """The blocks between one person and each of the others. Missing means none."""
    others = set(other_ids)
    if not others:
        return {}
    rows = db.scalars(
        select(UserBlock).where(
            or_(
                and_(UserBlock.blocker_user_id == viewer_id, UserBlock.blocked_user_id.in_(others)),
                and_(UserBlock.blocked_user_id == viewer_id, UserBlock.blocker_user_id.in_(others)),
            )
        )
    )
    states: dict[uuid.UUID, BlockState] = {}
    for row in rows:
        mine = row.blocker_user_id == viewer_id
        other = row.blocked_user_id if mine else row.blocker_user_id
        known = states.get(other, OPEN)
        states[other] = BlockState(False, row.id if mine else known.my_block_id)
    return states


def block_state(db: Session, viewer_id: uuid.UUID, other_id: uuid.UUID) -> BlockState:
    return block_states(db, viewer_id, [other_id]).get(other_id, OPEN)


def require_can_message(db: Session, sender_id: uuid.UUID, other_id: uuid.UUID) -> None:
    state = block_state(db, sender_id, other_id)
    if state.can_message:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You blocked them. Unblock them to send a message."
        if state.my_block_id
        else "Messages can't be sent in this chat.",
    )


def blocked_by(viewer_id: uuid.UUID) -> Select:
    """The people this viewer blocked, to leave out of a query."""
    return select(UserBlock.blocked_user_id).where(UserBlock.blocker_user_id == viewer_id)
