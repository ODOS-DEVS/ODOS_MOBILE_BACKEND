"""The notification switches decide what reaches the phone."""

from types import SimpleNamespace

import pytest

from app.models import User
from app.services import push_service


@pytest.mark.parametrize(
    ("allowed", "deals", "push_type", "sent"),
    [
        (True, True, "price_drop", True),
        (True, False, "price_drop", False),
        (True, False, "flash_sale_starting", False),
        (True, False, "voucher_expiring_soon", False),
        (True, False, "booking_update", True),
        (False, True, "booking_update", False),
    ],
)
def test_switches_are_kept_to(monkeypatch, allowed, deals, push_type, sent):
    calls = []
    monkeypatch.setattr(push_service, "_send_later", lambda job, *args, **kwargs: job(*args, **kwargs))
    monkeypatch.setattr(
        push_service.requests,
        "post",
        lambda *args, **kwargs: calls.append(kwargs["json"]) or SimpleNamespace(status_code=200, text="", json=dict),
    )
    user = User(expo_push_token="ExponentPushToken[test]", allow_notifications=allowed, discount_notifications=deals)
    push_service.send_expo_push_notification(user=user, title="T", body="B", data={"type": push_type})
    assert bool(calls) is sent
