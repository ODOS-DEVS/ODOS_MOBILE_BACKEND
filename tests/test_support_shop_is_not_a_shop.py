"""The shop ODOS talks through is not one anybody can buy from.

Support chat needs a store row to hang a thread on, so opening the first support
conversation creates one. It was created active, with `sort_order=0`, which put
it *first* in the shopper's store list -- ODOS's own name at the top of the
marketplace, leading to an empty shelf.

Nothing had leaked yet only because no support thread had been opened on
staging. The first one would have done it.
"""

from __future__ import annotations

from app.services.inventory_service import PLATFORM_STORE_SLUG


def test_there_is_one_definition_of_the_support_shop():
    """Two places create it and one filters it out. A second spelling of the
    slug in any of them puts it back in the marketplace."""
    import inspect

    from app.controllers import catalog_controller, chat_controller
    from app.controllers.admin import _shared

    for module in (chat_controller, _shared, catalog_controller):
        source = inspect.getsource(module)
        assert '"odos-official"' not in source, (
            f"{module.__name__} spells the slug itself instead of importing it"
        )


def test_the_shopper_listing_excludes_it_by_slug():
    """Filtered in the query, not left to the rotation dropping empty shops --
    that hid it by accident, and accidents get refactored away."""
    import inspect

    from app.controllers.catalog_controller import list_stores

    source = inspect.getsource(list_stores)
    assert "PLATFORM_STORE_SLUG" in source


def test_the_slug_is_what_both_creators_look_up():
    assert PLATFORM_STORE_SLUG == "odos-official"
