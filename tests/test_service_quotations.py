"""Quote-first flow: the price comes from the provider, once, and expires.

The quoted amount is the only figure in the services domain that originates
from a human rather than the catalogue, so these concentrate on the ways that
could be abused — a customer naming their own price, a stale quote being
honoured, a quote being accepted twice.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.models.service import Service, ServiceQuotation
from app.schemas.service import QuotationRequestWrite, QuotationSendWrite
from app.services.service_quotation_service import (
    DEFAULT_QUOTE_VALIDITY_DAYS,
    QuotationError,
    _assert_acceptable,
    can_accept,
    decline_quotation,
    live_offer,
    place_offer,
    send_quotation,
)


def make_quotation(**overrides) -> ServiceQuotation:
    q = ServiceQuotation(
        reference="QTE-100001",
        service_id="svc_1",
        store_id="store_1",
        customer_user_id=None,
        status=overrides.pop("status", "requested"),
        customer_brief="Rewire a three-bedroom house",
        currency="GHS",
    )
    q.quoted_amount = overrides.pop("quoted_amount", None)
    q.expires_at = overrides.pop("expires_at", None)
    for k, v in overrides.items():
        setattr(q, k, v)
    return q


class TestCustomerCannotSetThePrice:
    def test_request_schema_has_no_amount(self):
        assert "amount" not in QuotationRequestWrite.model_fields
        assert "quoted_amount" not in QuotationRequestWrite.model_fields

    def test_injected_amount_is_ignored(self):
        payload = QuotationRequestWrite.model_validate(
            {"brief": "Rewire a three-bedroom house", "amount": 1}
        )
        assert not hasattr(payload, "amount")

    def test_brief_must_be_substantive(self):
        """A two-word brief cannot be priced, so it is refused up front."""
        with pytest.raises(ValueError):
            QuotationRequestWrite.model_validate({"brief": "fix it"})


class TestSendingAQuote:
    def test_sets_amount_and_an_expiry(self):
        q = make_quotation()
        now = datetime(2026, 6, 1, tzinfo=UTC)

        send_quotation(None, q, amount=2500.0, now=now)

        assert q.status == "sent"
        assert q.quoted_amount == 2500.0
        assert q.expires_at == now + timedelta(days=DEFAULT_QUOTE_VALIDITY_DAYS)

    def test_provider_can_set_a_shorter_validity(self):
        q = make_quotation()
        now = datetime(2026, 6, 1, tzinfo=UTC)
        send_quotation(None, q, amount=100.0, validity_days=2, now=now)
        assert q.expires_at == now + timedelta(days=2)

    def test_a_quote_can_be_revised_before_acceptance(self):
        q = make_quotation()
        send_quotation(None, q, amount=1000.0)
        send_quotation(None, q, amount=1200.0)
        assert q.quoted_amount == 1200.0

    def test_cannot_quote_an_accepted_request(self):
        """Revising after acceptance would change an agreed price."""
        q = make_quotation(status="accepted")
        with pytest.raises(QuotationError, match="no longer be quoted"):
            send_quotation(None, q, amount=1.0)

    def test_negative_amount_is_refused(self):
        q = make_quotation()
        with pytest.raises(QuotationError, match="amount"):
            send_quotation(None, q, amount=-5.0)

    def test_schema_refuses_a_negative_amount(self):
        with pytest.raises(ValueError):
            QuotationSendWrite.model_validate({"amount": -1})


class TestAcceptance:
    def test_a_sent_quote_is_acceptable(self):
        now = datetime(2026, 6, 1, tzinfo=UTC)
        q = make_quotation(
            status="sent", quoted_amount=500.0, expires_at=now + timedelta(days=1)
        )
        _assert_acceptable(q, now)

    def test_an_expired_quote_is_refused(self):
        """The provider priced this weeks ago and may not still mean it."""
        now = datetime(2026, 6, 1, tzinfo=UTC)
        q = make_quotation(
            status="sent", quoted_amount=500.0, expires_at=now - timedelta(seconds=1)
        )
        with pytest.raises(QuotationError, match="expired"):
            _assert_acceptable(q, now)

    def test_cannot_accept_before_a_price_exists(self):
        now = datetime(2026, 6, 1, tzinfo=UTC)
        with pytest.raises(QuotationError, match="no quotation to accept"):
            _assert_acceptable(make_quotation(status="requested"), now)

    def test_cannot_accept_twice(self):
        now = datetime(2026, 6, 1, tzinfo=UTC)
        q = make_quotation(status="accepted", quoted_amount=500.0)
        with pytest.raises(QuotationError, match="already accepted"):
            _assert_acceptable(q, now)

    def test_cannot_accept_a_declined_quote(self):
        now = datetime(2026, 6, 1, tzinfo=UTC)
        q = make_quotation(status="declined", quoted_amount=500.0)
        with pytest.raises(QuotationError, match="no quotation to accept"):
            _assert_acceptable(q, now)


class TestClosing:
    def test_customer_declining_marks_declined(self):
        q = make_quotation(status="sent", quoted_amount=100.0)
        decline_quotation(q, by_provider=False)
        assert q.status == "declined"

    def test_provider_withdrawing_is_recorded_separately(self):
        """Who walked away matters when a provider's record is reviewed."""
        q = make_quotation(status="sent", quoted_amount=100.0)
        decline_quotation(q, by_provider=True)
        assert q.status == "withdrawn"

    def test_cannot_close_an_accepted_quote(self):
        q = make_quotation(status="accepted")
        with pytest.raises(QuotationError, match="already closed"):
            decline_quotation(q)


class TestNegotiation:
    """Counters from both sides.

    A provider who says "GH₵1,400, two coats, I supply the paint" expects
    "I'll buy the paint myself" back. Take-it-or-leave-it turns that into a
    dead request, which is not how work is bought here.
    """

    def _offer(self, quotation, role, amount, **kw):
        return place_offer(quotation, actor_role=role, user_id=None, amount=amount, **kw)

    def test_a_customer_can_counter_the_provider(self):
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1400.0, message="Two coats, I supply the paint.")
        self._offer(q, "customer", 1000.0, message="I'll buy the paint myself.")

        assert [o.actor_role for o in q.offers] == ["provider", "customer"]
        assert q.quoted_amount == 1000.0

    def test_only_one_offer_is_ever_live(self):
        """Two acceptable prices would make "accept" ambiguous about which."""
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1400.0)
        self._offer(q, "customer", 1000.0)
        self._offer(q, "provider", 1150.0)

        assert [o.status for o in q.offers] == ["superseded", "superseded", "pending"]
        assert live_offer(q).amount == 1150.0

    def test_losing_numbers_are_kept(self):
        """The movement between numbers is what makes the last one feel
        settled rather than imposed."""
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1400.0)
        self._offer(q, "customer", 1000.0)

        assert len(q.offers) == 2
        assert q.offers[0].amount == 1400.0

    def test_you_cannot_accept_your_own_offer(self):
        """Otherwise "I'll do it for GH₵1,150" becomes a sale the other side
        never agreed to."""
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1150.0)

        assert can_accept(q, actor_role="customer") is True
        assert can_accept(q, actor_role="provider") is False

    def test_either_side_can_accept_what_the_other_put_up(self):
        q = make_quotation(status="sent")
        self._offer(q, "customer", 900.0)
        assert can_accept(q, actor_role="provider") is True

    def test_a_customer_counter_is_not_published_as_the_provider_message(self):
        """`provider_message` is shown as the provider's terms; a customer's
        words appearing there would misattribute the offer."""
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1400.0, message="Two coats.")
        self._offer(q, "customer", 1000.0, message="Too much.")

        assert q.provider_message == "Two coats."

    def test_a_closed_request_takes_no_more_offers(self):
        for closed in ("accepted", "declined", "withdrawn", "expired"):
            q = make_quotation(status=closed)
            with pytest.raises(QuotationError, match="closed"):
                self._offer(q, "customer", 500.0)

    def test_an_offer_needs_a_real_side_and_a_real_amount(self):
        q = make_quotation(status="sent")
        with pytest.raises(QuotationError):
            self._offer(q, "nobody", 500.0)
        with pytest.raises(QuotationError):
            self._offer(q, "customer", -1.0)

    def test_declining_closes_the_live_offer_too(self):
        """A rejected price must not stay acceptable on a dead request."""
        q = make_quotation(status="sent")
        self._offer(q, "provider", 1400.0)
        decline_quotation(q)

        assert live_offer(q) is None
        assert q.offers[-1].status == "rejected"

    def test_nothing_is_live_before_anyone_has_offered(self):
        q = make_quotation(status="requested")
        assert live_offer(q) is None
        assert can_accept(q, actor_role="customer") is False


def test_a_quote_names_the_service_it_is_for():
    """Its listing can be paused or in review, where the shopper can no longer read the name."""
    q = make_quotation()
    assert q.service_title is None
    q.service = Service(id="svc_1", title="Party table dressing")
    assert q.service_title == "Party table dressing"
