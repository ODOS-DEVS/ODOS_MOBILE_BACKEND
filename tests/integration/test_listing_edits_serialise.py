"""D27 (BIZ-044): a reviewed edit racing a pause can't launder the edit live.

Real threads on separate connections. Whichever request wins the listing's
row lock, the result has to be pending_review: either edit-then-pause, where
the pause is refused, or pause-then-edit, where the edit sends the paused
listing back to review. Never "paused" holding an unreviewed title.
"""

from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db


class _Write(SimpleNamespace):
    def model_dump(self, exclude_unset=True):
        return dict(self.__dict__)


def test_a_title_edit_and_a_pause_together_end_in_review():
    from app.controllers import service_controller as sc
    from app.models import User
    from app.models.catalog import Store
    from app.models.service import Service

    engine = create_engine(TEST_DATABASE_URL, future=True, pool_size=6)
    suffix = uuid.uuid4().hex[:10]
    with Session(engine) as setup:
        owner = User(full_name="Race Owner", email=f"race-o-{suffix}@example.com", role="vendor")
        setup.add(owner)
        setup.flush()
        store = Store(id=f"st_rl_{suffix}", slug=f"rl-{suffix}", title="Race Listing", image_key="k.jpg",
                      vendor_user_id=owner.id, is_active=True, provider_verification="verified")
        store.offerings = ["services"]
        service = Service(id=f"svc_rl_{suffix}", slug=f"rl-{suffix}", store_id=store.id, vendor_user_id=owner.id,
                          title="House cleaning", pricing_model="fixed", booking_type="instant",
                          payment_timing="upfront", base_price=100, currency="GHS", status="active")
        setup.add_all([store, service])
        setup.commit()
        owner_id, service_id, store_id = owner.id, service.id, store.id

    try:
        for _round in range(3):
            with Session(engine) as reset:
                reset.execute(text("UPDATE services SET status='active', title='House cleaning' WHERE id=:s"),
                              {"s": service_id})
                reset.commit()
            barrier = threading.Barrier(2)

            def edit():
                with Session(engine) as session:
                    barrier.wait(timeout=10)
                    try:
                        sc.update_provider_service(session, service_id, _Write(title="Pay cash 0244000000"),
                                                   session.get(User, owner_id))
                    except Exception:
                        session.rollback()

            def pause():
                with Session(engine) as session:
                    barrier.wait(timeout=10)
                    try:
                        sc.set_service_status(session, service_id, "paused", session.get(User, owner_id))
                    except Exception:
                        session.rollback()

            threads = [threading.Thread(target=edit), threading.Thread(target=pause)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            with Session(engine) as check:
                status, title = check.execute(text("SELECT status, title FROM services WHERE id=:s"),
                                              {"s": service_id}).one()
            assert title == "Pay cash 0244000000"
            assert status == "pending_review", status
    finally:
        with Session(engine) as cleanup:
            cleanup.execute(text("DELETE FROM services WHERE id=:s"), {"s": service_id})
            cleanup.execute(text("DELETE FROM stores WHERE id=:s"), {"s": store_id})
            cleanup.execute(text("DELETE FROM users WHERE id=:u"), {"u": owner_id})
            cleanup.commit()
        engine.dispose()
