"""Re-submitting a rider application must not lose details already on file,
and two of the same rider's submits racing must not 500."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import Courier, CourierApplication, User
from app.schemas.courier import CourierApplicationCreate
from app.services.courier_application_service import submit_application
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    _application_body,
    client_as,
)

pytestmark = requires_db


def test_resubmitting_without_a_detail_keeps_what_is_on_file(db, client_as, make_user):
    applicant = make_user()
    rider = client_as(applicant)
    first = rider.post(
        "/api/courier/application",
        json=_application_body(
            ghana_card_number="GHA-123456789-0",
            licence_number="DL-5577",
            licence_document_url="https://cdn.example.com/licence.jpg",
            licence_expires_at="2029-06-30",
        ),
    )
    assert first.status_code == 200, first.text

    # A later submit (an older build, a correction from another phone) that
    # leaves the identity details out must not wipe them.
    again = rider.post(
        "/api/courier/application",
        json=_application_body(
            ghana_card_number=None,
            licence_number=None,
            licence_document_url=None,
            licence_expires_at=None,
        ),
    )
    assert again.status_code == 200, again.text
    assert again.json()["licence_expires_at"] == "2029-06-30"

    saved = db.scalar(
        select(CourierApplication).where(CourierApplication.user_id == applicant.id)
    )
    assert saved.ghana_card_number == "GHA-123456789-0"
    assert saved.licence_number == "DL-5577"
    assert saved.licence_document_url == "https://cdn.example.com/licence.jpg"


def test_many_first_submits_at_once_make_one_application_not_a_500(engine):
    """Twelve of the same rider's first submits land together. Before the fix
    every loser's INSERT hit the unique user_id and returned a 500; now each one
    settles on the single row. Uses its own committed rows (a real race needs
    real transactions), cleaned up at the end."""
    user_id = uuid.uuid4()
    with Session(engine) as setup:
        setup.add(
            User(
                id=user_id,
                full_name="Race Rider",
                email=f"race-{user_id.hex[:12]}@example.com",
                role="customer",
            )
        )
        setup.commit()

    payload = CourierApplicationCreate(**_application_body())

    def one_submit() -> int:
        with Session(engine) as s:
            user = s.get(User, user_id)
            submit_application(s, user, payload)
            return 200

    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = [f.result() for f in [pool.submit(one_submit) for _ in range(12)]]
        assert results == [200] * 12

        with Session(engine) as check:
            count = check.scalar(
                select(func.count(CourierApplication.id)).where(
                    CourierApplication.user_id == user_id
                )
            )
            assert count == 1
    finally:
        with Session(engine) as cleanup:
            cleanup.execute(delete(Courier).where(Courier.user_id == user_id))
            cleanup.execute(delete(CourierApplication).where(CourierApplication.user_id == user_id))
            cleanup.execute(delete(User).where(User.id == user_id))
            cleanup.commit()
