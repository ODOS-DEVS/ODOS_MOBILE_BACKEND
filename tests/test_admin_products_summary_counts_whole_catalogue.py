"""The admin products page counts the whole catalogue, not the rows it loaded.

Found on staging: with one page of 15 loaded the tabs read "All 15, Active 1"
over a catalogue with hundreds of live products.
"""

from __future__ import annotations

import uuid

from app.controllers.admin.products import list_admin_products, summarize_admin_products
from app.models import Product


def _product(db, *, status: str, stock: int = 5) -> None:
    pid = f"qa-sum-{uuid.uuid4().hex[:8]}"
    db.add(Product(id=pid, title=pid, price=10, image_key="qa", stock=stock, status=status,
                   is_active=status == "active"))


def test_summary_counts_every_product_not_one_page(db, make_user):
    admin = make_user("admin")
    before = summarize_admin_products(db, admin)
    for _ in range(4):
        _product(db, status="active")
    _product(db, status="pending")
    _product(db, status="active", stock=0)
    db.flush()

    after = summarize_admin_products(db, admin)

    assert after["total"] - before["total"] == 6
    assert after["by_status"].get("active", 0) - before["by_status"].get("active", 0) == 5
    assert after["by_status"].get("pending", 0) - before["by_status"].get("pending", 0) == 1
    assert after["out_of_stock"] - before["out_of_stock"] == 1
    # One page is smaller than the catalogue; the summary is not.
    page = list_admin_products(db, admin, limit=2, offset=0)
    assert len(page.items) == 2 and after["total"] >= 6
