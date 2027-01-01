"""Who may read a private conversation, and who may answer as ODOS.

Chat threads carry the most sensitive text on the platform: negotiated prices,
addresses, complaints, and whatever two people say to each other in private.

Being an administrator used to be the whole check. `_authorize_thread_participation`
read `user.role != UserRole.ADMIN`, so every administrator could open every
thread no matter what their role granted. Measured on a running stack with an
account on the **Market Manager** role -- whose job is maintaining market
listings, and which holds no support permission at all:

    GET /api/chat/threads/{a shopper's chat with a vendor}/messages   200
    GET /api/chat/threads/{that shopper's complaint to ODOS}/messages 200

Both returned the full message bodies. `support.view` exists precisely to draw
that line and the built-in roles already do; this is the controller honouring
it. Reading needs `support.view`, replying as ODOS needs `support.respond`, and
changing a thread's status needs `support.manage`, so a read-only support role
cannot speak for ODOS.

The two people in the conversation are unaffected, and that is asserted here
too -- a privacy fix that locks out the participants is not a fix.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SOURCE = Path("app/controllers/chat_controller.py").read_text()


def _function_source(name: str) -> str:
    """The source of one top-level function, to the next one or end of file.

    `index` with no fallback raised ValueError on the last function in the
    module, which is exactly the one carrying the `support.manage` guard.
    """
    start = SOURCE.index(f"def {name}(")
    nxt = SOURCE.find("\ndef ", start + 10)
    return SOURCE[start:] if nxt == -1 else SOURCE[start:nxt]


def _guard_body() -> str:
    """The guard with its docstring removed.

    The prose explains the rule and names `has_permission`, so a test reading
    the body for that name matched the explanation rather than the code.
    """
    body = _function_source("_authorize_thread_participation")
    opening = body.index('"""')
    closing = body.index('"""', opening + 3) + 3
    return body[:opening] + body[closing:]


def test_participants_are_allowed_without_any_permission():
    """The customer and the vendor own the conversation."""
    body = _guard_body()
    assert "else {thread.customer_user_id, thread.vendor_user_id}" in body
    assert "if user.id in participants:" in body
    # and they return before any permission is consulted
    assert body.index("return") < body.index("has_permission")


def test_being_an_administrator_is_no_longer_sufficient():
    body = _guard_body()
    assert "has_permission(db, user, admin_permission)" in body
    assert "user.role != UserRole.ADMIN" not in body, (
        "the blanket admin bypass is back: every admin can read every private chat"
    )


def test_reading_defaults_to_the_least_powerful_permission():
    """A caller that forgets to say which permission gets the read one, not a
    bypass."""
    body = _guard_body()
    assert 'admin_permission: str = "support.view"' in body


@pytest.mark.parametrize(
    "function,permission",
    [
        ("list_chat_messages", None),            # the default, support.view
        ("post_chat_message", "support.respond"),
        ("delete_chat_message", "support.view"),
        ("update_support_thread_status", "support.manage"),
    ],
)
def test_each_action_asks_for_the_permission_it_needs(function, permission):
    """Answering a customer as ODOS is a different act from reading the thread,
    and resolving it is a third."""
    block = _function_source(function)
    call = re.search(r"_authorize_thread_participation\(([^)]*)\)", block)
    assert call, f"{function} does not authorise the thread at all"
    args = call.group(1)
    assert args.startswith("db, thread, user"), args
    if permission is None:
        assert "admin_permission" not in args
    else:
        assert f'admin_permission="{permission}"' in args


def test_every_thread_lookup_is_authorised():
    """`_load_thread` takes an id and trusts it -- it has no user filter at all,
    which is correct for a loader and fatal if a caller forgets the guard."""
    loads = SOURCE.count("_load_thread(db, thread_id)") + SOURCE.count(
        "_load_thread(db, message.thread_id)"
    )
    guards = SOURCE.count("_authorize_thread_participation(db, thread, user")
    assert guards >= 4, f"only {guards} authorised call sites"
    assert guards >= loads - 2, (
        f"{loads} thread loads but only {guards} guards — a path may be unprotected"
    )


def test_deleting_still_requires_owning_the_message():
    """Support reading a thread must not also mean deleting what people said."""
    start = SOURCE.index("def delete_chat_message(")
    block = SOURCE[start : start + 1400]
    assert "message.sender_user_id != user.id" in block
    assert "You can only delete your own messages." in block
