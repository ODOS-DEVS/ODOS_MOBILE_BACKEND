"""Chat could be flooded, and a single invisible byte returned a 500.

Two findings from exercising chat on a running stack.

**No ceiling on sending.** Twenty-five messages posted concurrently were all
accepted (25 × 201). Chat was the one write path with no limit at all, so one
account could fill a vendor's inbox -- or a vendor a shopper's -- as fast as it
could open connections.

**A NUL byte crashed the request.** `{"body": "before\\x00after"}` reached
Postgres, which refuses 0x00 in text columns, and the DataError surfaced as
"Something went wrong on our end." with a full traceback. Not chat-specific:
the same byte in a profile name did the same thing, so it is handled once for
the whole API rather than per endpoint.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.rate_limit import limit_chat_message

RATE_LIMIT_SOURCE = Path("app/core/rate_limit.py").read_text()
MAIN_SOURCE = Path("app/main.py").read_text()
ROUTE_SOURCE = Path("app/routes/chat.py").read_text()


def _rules():
    """The rules `limit_chat_message` builds, captured without Redis."""
    captured = []
    import app.core.rate_limit as module

    original = module.enforce_rate_limits_with_memory_fallback
    module.enforce_rate_limits_with_memory_fallback = lambda rules: captured.extend(rules)
    try:
        limit_chat_message(type("U", (), {"id": "11111111-1111-1111-1111-111111111111"})())
    finally:
        module.enforce_rate_limits_with_memory_fallback = original
    return captured


def test_sending_a_chat_message_is_rate_limited():
    rules = _rules()
    assert rules, "chat messages are not rate limited at all"


def test_the_limit_is_per_account_not_per_thread():
    """Per-thread would be worked around by spreading the same flood across
    threads; the harm is one sender, so the ceiling follows the sender."""
    for rule in _rules():
        assert "user" in rule.scope, rule.scope


def test_the_burst_window_is_above_human_conversation():
    """A limit that interrupts a real back-and-forth is worse than none."""
    minute = [r for r in _rules() if r.window_seconds == 60]
    assert minute, "no short window; a burst is unconstrained"
    assert minute[0].limit >= 15, "too tight for a rapid exchange"
    assert minute[0].limit <= 60, "a message a second is not a conversation"


def test_a_long_session_is_also_bounded():
    hour = [r for r in _rules() if r.window_seconds == 3600]
    assert hour, "no hourly ceiling; a slow flood is unconstrained"
    assert hour[0].limit > _rules()[0].limit, "the hour must allow more than the minute"


def test_the_route_applies_the_limit():
    """A limiter nothing calls protects nothing."""
    assert "limit_chat_message(current_user)" in ROUTE_SOURCE
    send = ROUTE_SOURCE[ROUTE_SOURCE.index("async def create_thread_message") :]
    assert send.index("limit_chat_message") < send.index("post_chat_message")


def test_unstorable_text_is_a_bad_request_not_a_server_error():
    assert "@app.exception_handler(DataError)" in MAIN_SOURCE
    handler = MAIN_SOURCE[MAIN_SOURCE.index("async def data_error_handler") :]
    assert "status_code=400" in handler
    assert "NUL (0x00)" in handler


def test_the_handler_says_what_to_do_about_it():
    """The byte is invisible and usually pasted in, so "invalid input" leaves
    the sender staring at text that looks fine."""
    handler = MAIN_SOURCE[MAIN_SOURCE.index("async def data_error_handler") :]
    assert "Remove it and try again" in handler


def test_the_handler_does_not_leak_the_database_error():
    """Postgres' own wording names the column and the type."""
    handler = MAIN_SOURCE[
        MAIN_SOURCE.index("async def data_error_handler") : MAIN_SOURCE.index(
            "async def data_error_handler"
        )
        + 1600
    ]
    returned = handler[handler.index("return JSONResponse") :]
    assert "message" not in returned, "the raw DataError text is sent to the caller"


@pytest.mark.parametrize("scope_fragment", ["chat:message:user"])
def test_the_scope_is_namespaced_to_chat(scope_fragment):
    """A scope shared with another feature would have them consume each other's
    allowance."""
    assert all(r.scope.startswith(scope_fragment) for r in _rules())
