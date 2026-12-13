"""The number a campaign advertises is a number a shopper can reach.

A campaign card said "190 products" and its page showed 30, with no way to the
rest. Reported twice as the count being wrong. It never was -- the count is the
true total and the products were what was missing.

The rule worth protecting is not "the count is correct", which it already was.
It is that the count and the reachable products agree *by construction*, under
every combination of settings an admin can pick: a marketplace sweep, a manual
list, a category rule, a vendor-nomination campaign, a `max_products` cap, and
out-of-stock hiding on or off.

These tests read the resolver's contract rather than hitting a database, so
they run everywhere. The contract is what broke, not the SQL.
"""

from __future__ import annotations

import inspect

from app.services import campaign_service


class TestTheResolverContract:
    def test_total_is_counted_after_the_cap_not_before(self):
        """`max_products` must shrink the advertised number too.

        Capping the list and reporting the uncapped total would advertise
        products the page is configured never to show.
        """
        src = inspect.getsource(campaign_service.resolve_campaign_products)
        cap = src.index("products = products[:max_cap]")
        recount = src.index("total = len(products)", cap)
        assert recount > cap, "total must be recomputed after max_products is applied"

    def test_the_page_is_a_slice_of_the_very_list_that_was_counted(self):
        """Count and page come from one list, so they cannot disagree."""
        src = inspect.getsource(campaign_service.resolve_campaign_products)
        assert "page = products[offset : offset + limit]" in src
        assert "return page, total" in src

    def test_counting_reuses_the_resolver_rather_than_its_own_query(self):
        """A second query is a second thing to drift."""
        src = inspect.getsource(campaign_service.count_campaign_products)
        assert "resolve_campaign_products" in src

    def test_a_vendor_nomination_campaign_with_no_nominations_claims_nothing(self):
        """Zero, not the marketplace. A campaign made of nominations that has
        none is empty, and must not fall through to a category or sweep rule."""
        src = inspect.getsource(campaign_service.resolve_campaign_products)
        optin = src.index("if campaign.allow_vendor_opt_in:")
        assert "return [], 0" in src[optin : optin + 400]

    def test_a_campaign_with_no_rules_claims_nothing(self):
        """Rather than silently matching everything."""
        src = inspect.getsource(campaign_service.resolve_campaign_products)
        assert "else:\n            return [], 0" in src


class TestWhatTheClientIsToldToDo:
    def test_the_response_reports_whether_more_remain(self):
        """Without `has_more`, a client cannot know to ask again -- which is
        exactly how the page stopped at its first 30."""
        from app.schemas.catalog import MerchandisingCampaignDetailRead

        fields = MerchandisingCampaignDetailRead.model_fields
        assert "has_more" in fields
        assert "product_count" in fields

    def test_has_more_is_derived_from_the_total_not_from_the_page_size(self):
        from app.controllers import campaign_controller

        src = inspect.getsource(campaign_controller.get_public_campaign_detail)
        assert "offset + len(serialized) < total" in src
