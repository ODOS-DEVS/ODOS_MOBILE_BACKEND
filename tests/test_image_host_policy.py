"""Merchandising images have to be ours.

The homepage was serving a campaign banner hotlinked from a Brave search-proxy
URL wrapping `img.magnific.com/premium-photo/...`. Nothing refused it: the
column is a 500-character string and the only validator stripped whitespace.
"""

from __future__ import annotations

import pydantic
import pytest

from app.schemas.admin import AdminMerchandisingCampaignUpsert
from app.services.image_host_policy import DisallowedImageHost, validate_image_url

CAMPAIGN = {"slug": "new-arrivals", "title": "New Arrivals"}


class TestTheUrlPolicy:
    def test_cloudinary_is_ours(self):
        url = "https://res.cloudinary.com/dvvjxorpm/image/upload/v1/a.jpg"
        assert validate_image_url(url) == url

    def test_relative_paths_are_bundled_assets(self):
        assert validate_image_url("/banners/sale.png") == "/banners/sale.png"

    def test_protocol_relative_is_not_a_path(self):
        """`//evil.test/a.jpg` starts with a slash but is a foreign host."""
        with pytest.raises(DisallowedImageHost):
            validate_image_url("//img.magnific.com/premium-photo/x.jpg")

    def test_absent_and_blank_mean_no_image(self):
        assert validate_image_url(None) is None
        assert validate_image_url("   ") is None

    def test_the_url_that_was_actually_live(self):
        with pytest.raises(DisallowedImageHost, match="imgs.search.brave.com"):
            validate_image_url("https://imgs.search.brave.com/5MSS/rs:fit:860:0:0:0/g:ce/aHR0")

    def test_the_stock_photo_behind_the_proxy(self):
        with pytest.raises(DisallowedImageHost, match="img.magnific.com"):
            validate_image_url("https://img.magnific.com/premium-photo/new-arrivals.jpg")

    def test_a_typo_is_reported_as_a_typo(self):
        """Not "not hosted on <nonsense>", which reads as gibberish to an admin."""
        with pytest.raises(DisallowedImageHost, match="does not look like"):
            validate_image_url("not a url at all")

    def test_a_lookalike_host_is_refused(self):
        with pytest.raises(DisallowedImageHost):
            validate_image_url("https://res.cloudinary.com.evil.test/a.jpg")


class TestTheCampaignForm:
    def test_an_uploaded_image_saves(self):
        row = AdminMerchandisingCampaignUpsert(
            **CAMPAIGN, banner_image_url="https://res.cloudinary.com/x/image/upload/a.jpg"
        )
        assert row.banner_image_url.endswith("a.jpg")

    @pytest.mark.parametrize("field", ["banner_image_url", "thumbnail_image_url"])
    def test_both_image_fields_are_policed(self, field):
        """The live campaign had the hotlink in both of them."""
        with pytest.raises(pydantic.ValidationError):
            AdminMerchandisingCampaignUpsert(
                **CAMPAIGN, **{field: "https://imgs.search.brave.com/5MSS/rs:fit:860"}
            )

    def test_a_campaign_with_no_images_is_still_valid(self):
        row = AdminMerchandisingCampaignUpsert(**CAMPAIGN)
        assert row.banner_image_url is None
