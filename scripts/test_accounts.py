"""Accounts, a shop and two GH₵ 1 products for testers.

    python scripts/test_accounts.py            what is on and off
    python scripts/test_accounts.py on         asks for a password, then switches everything on
    python scripts/test_accounts.py off        switches everything off; orders are kept

Every account signs in with an address of the ODOS support inbox, such as
odos.support+odosdemorider@gmail.com. Payments and deliveries made with them are real.
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.security import hash_password
from app.models import Courier, Product, Store, User

SHOP, NOTEBOOK, SHIRT = "st_odos_demo", "vendor-product-8c395c2c2fe9", "odos-test-shirt"
PEOPLE = {
    "shopper": {}, "shopper2": {}, "shopper3": {},
    "seller": {"role": "vendor", "vendor_status": "approved"},
    "rider": {"role": "courier", "courier_status": "approved"},
    "rider2": {"role": "courier", "courier_status": "approved"},
}
mail = {k: f"odos.support+odosdemo{k}@gmail.com" for k in PEOPLE}
action = sys.argv[1] if len(sys.argv) > 1 else ""
db = SessionLocal()
found = {k: db.scalar(select(User).where(User.email == mail[k])) for k in PEOPLE}
for k, u in found.items():
    if u and not u.full_name.startswith("Demo "):
        sys.exit(f"Stopped: {k} address belongs to an account that is not a demo. Nothing changed.")
shop, notebook = db.get(Store, SHOP), db.get(Product, NOTEBOOK)

if action == "on":
    password = getpass.getpass("Choose a password for testers (12+ characters, nothing shows as you type): ")
    if len(password) < 12 or password != getpass.getpass("Type it again: "):
        sys.exit("Too short, or the two did not match. Nothing changed. Run it again.")
    for k, extra in PEOPLE.items():
        u = found[k]
        if u is None:
            u = found[k] = User(full_name=f"Demo {k.title()}", email=mail[k], **extra)
            db.add(u)
        u.hashed_password = hash_password(password)
        u.is_active = u.is_verified = True
        u.token_version = (u.token_version or 0) + 1
    db.flush()
    for k in ("rider", "rider2"):
        if db.scalar(select(Courier).where(Courier.user_id == found[k].id)) is None:
            db.add(Courier(user_id=found[k].id, vehicle_type="motorbike", plate_number="DEMO"))
    if shop is None:
        shop = Store(
            id=SHOP, slug="odos-test-shop", title="ODOS Test Shop", image_key="demo", address="Oxford Street, Osu",
            city="Osu", region="Greater Accra", latitude=5.5560, longitude=-0.1820,
        )
        db.add(shop)
    shop.description = "For ODOS testers only. Nothing is sold here."
    shop.is_active, shop.status, shop.vendor_user_id = True, "active", found["seller"].id
    shop.free_delivery_threshold, shop.delivery_mode = 0, "odos"
    words = "For ODOS testers only: a real payment of GH₵ 1, with free delivery. Nothing is sold here."
    if notebook is None:
        notebook = Product(id=NOTEBOOK, image_key="bag", category="Books & Stationery", category_slugs=["books-stationery"])
        db.add(notebook)
    shirt = db.get(Product, SHIRT)
    if shirt is None:
        shirt = Product(
            id=SHIRT, image_key=notebook.image_key, image_url=notebook.image_url, image_urls=notebook.image_urls,
            category=notebook.category, category_slugs=notebook.category_slugs,
            size_options=["S", "M", "L"], color_options=["Black", "Orange"],
        )
        db.add(shirt)
    notebook.title, shirt.title = "ODOS Test Notebook (testers only)", "ODOS Test Shirt (testers only)"
    for p in (notebook, shirt):
        p.store_id, p.vendor_user_id = SHOP, found["seller"].id
        p.price, p.old_price, p.stock, p.description = 1, None, 200, words
        p.is_active, p.status = True, "active"
    db.commit()
    print("READY. Sign in with:", *[f"  {k:9} {m}" for k, m in mail.items()], sep="\n")
elif action == "off":
    for u in filter(None, found.values()):
        u.is_active, u.hashed_password = False, None
        u.token_version = (u.token_version or 0) + 1
        for c in db.scalars(select(Courier).where(Courier.user_id == u.id)):
            c.is_online = False
    if shop:
        shop.is_active, shop.status = False, "draft"
        for p in db.scalars(select(Product).where(Product.store_id == SHOP)):
            p.is_active = False
    db.commit()
    print("Test accounts, shop and products are off. Orders are kept for the records.")
else:
    for k, u in found.items():
        print(k, "missing" if u is None else ("on" if u.is_active else "off"))
    print("shop", "missing" if shop is None else shop.status, "| notebook", "missing" if notebook is None else notebook.stock)
