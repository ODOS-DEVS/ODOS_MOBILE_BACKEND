"""A town missing from the lists can be typed, and carries nothing but its name."""

import pytest
from pydantic import ValidationError

from app.core.place_name import clean_place_name, refuse_link
from app.schemas.account import AddressCreate, AddressUpdate
from app.schemas.user import UserUpdate

ADDRESS = {"full_name": "Ama Mensah", "phone": "0241234567", "street": "Blue gate", "region": "Volta"}


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("Agbozume", "Agbozume"),
        ("  Ada   (Foah) ", "Ada (Foah)"),
        ("Teshie-Nungua", "Teshie-Nungua"),
        ("St. John's, Community 18/19", "St. John's, Community 18/19"),
        ("Ɔdɔ Kɛse", "Ɔdɔ Kɛse"),
        ("Ho\u200b\u202eHoe", "HoHoe"),
        ("Ada\nFoah", "Ada Foah"),
    ],
)
def test_real_names_are_kept_and_tidied(typed, kept):
    assert clean_place_name(typed) == kept


@pytest.mark.parametrize(
    "typed",
    ["", "  ", "A", "12345", "...", "<b>Ho</b>", "https://evil.com", "www.evil", "prize.shop", "Ho 🎁", "=SUM(A1)", "Ho; drop", "{{7*7}}", "\u200b\u200b"],
)
def test_anything_else_is_refused(typed):
    with pytest.raises(ValueError):
        clean_place_name(typed)


def test_addresses_and_profiles_follow_the_rule():
    assert AddressCreate(**ADDRESS, city=" Agbozume ", area="Block B #4").city == "Agbozume"
    assert UserUpdate(city="Agbozume").city == "Agbozume"
    assert UserUpdate(city="").city is None
    for make in (
        lambda: AddressCreate(**ADDRESS, city="win at evil.com"),
        lambda: AddressCreate(**ADDRESS, city="Ho", area="www.evil.com"),
        lambda: AddressUpdate(city="<script>"),
        lambda: UserUpdate(city="evil.com/prize"),
    ):
        with pytest.raises(ValidationError):
            make()


def test_an_old_address_can_still_be_paid_for_but_not_with_a_link():
    assert refuse_link("Accra #2 ") == "Accra #2"
    with pytest.raises(ValueError):
        refuse_link("Accra www.evil.com")


def test_a_rider_applying_writes_any_town_but_no_link():
    from app.schemas.courier import CourierApplicationCreate

    def town(city):
        return CourierApplicationCreate(
            full_name="Kofi Boateng",
            phone_number="0200000101",
            vehicle_type="motorbike",
            region="Volta",
            city=city,
        ).city

    assert town("  Agbozume ") == "Agbozume"
    for bad in ("www.evil.com", "<b>Ho</b>", "12"):
        with pytest.raises(ValueError):
            town(bad)
