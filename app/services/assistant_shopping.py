"""Finding, and setting side by side, what shops on ODOS really sell. Only what a shopper may buy today."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field, replace

from sqlalchemy import String, func, or_, select
from sqlalchemy.orm import Session

from app.controllers.catalog_controller import list_catalog_products, serialize_catalog_products
from app.models import Market, Product, Store
from app.schemas.assistant import AssistantComparison, AssistantComparisonRow, AssistantProductRead, AssistantStoreRead
from app.schemas.catalog import ProductRead
from app.services.assistant_request import Wanted, is_a_thing, singular, ways_to_say, words_of
from app.services.inventory_service import customer_visible_product_filters
from app.services.money_text import cedis

PAGE = 6
#: What a word is worth when it is in a product's name or where it is filed.
_NAMED = 4.0
#: More rows than anyone scrolls through, few enough to score in a blink.
CANDIDATES = 400


def money(amount) -> str:
    """As the apps show it: no pesewas when there are none."""
    return cedis(amount).removesuffix(".00")


@dataclass
class Found:
    products: list[AssistantProductRead] = field(default_factory=list)
    wanted: Wanted = field(default_factory=Wanted)
    #: How many fit, shown or not.
    total: int = 0
    #: What had to be let go to find anything: "colour", "price", "size", "words", "sale".
    gave_up: tuple[str, ...] = ()
    #: The word as it was read, when it was spelt another way.
    read_as: dict[str, str] = field(default_factory=dict)
    #: What was looked for in the end, after anything was let go.
    used: Wanted = field(default_factory=Wanted)


def as_card(item: ProductRead, shop: str | None = None) -> AssistantProductRead:
    return AssistantProductRead(
        id=item.id, title=item.title, price=item.price, old_price=item.old_price, discount=item.discount,
        image_url=item.image_url, image_key=item.image_key, store_id=item.store_id, store_name=shop,
        rating=item.rating, reviews=item.reviews, category=item.category, stock=item.stock,
        color_options=item.color_options, size_options=item.size_options, is_negotiable=item.is_negotiable,
    )


def cards(db: Session, products: list[Product]) -> list[AssistantProductRead]:
    shops = dict(
        db.execute(select(Store.id, Store.title).where(Store.id.in_({p.store_id for p in products if p.store_id}))).all()
    ) if products else {}
    return [as_card(item, shops.get(item.store_id)) for item in serialize_catalog_products(db, products)]


def _candidates(db: Session, wanted: Wanted, store_id: str | None) -> list[tuple[Product, str]]:
    statement = (
        select(Product, Store.title, Store.city, Store.address, Market.title)
        .join(Store, Product.store_id == Store.id)
        .outerjoin(Market, Store.market_slug == Market.slug)
        .where(customer_visible_product_filters(), Store.is_on_vacation.is_(False))
        .order_by(Product.sort_order, Product.created_at.desc())
        .limit(CANDIDATES)
    )
    if store_id:
        statement = statement.where(Product.store_id == store_id)
    if wanted.words:
        said = {way for word in wanted.words for way in ways_to_say(word)}
        places = (Product.title, Product.category, Product.subcategory, Product.description, Store.title, Store.city,
                  Store.address, Market.title, Product.audience_slug, func.array_to_string(Product.subcategory_slugs, " ", type_=String))
        statement = statement.where(or_(*(place.icontains(way, autoescape=True) for way in said for place in places)))
    return [(row[0], " ".join(part for part in row[1:] if part)) for row in db.execute(statement).all()]


def _fit(product: Product, shop: str, wanted: Wanted) -> tuple[int, float]:
    """How many of the ideas it meets, and how well."""
    title = [singular(word) for word in words_of(product.title)]
    filed = {singular(word) for word in words_of(f"{product.category} {product.subcategory} {product.audience_slug} {' '.join(product.subcategory_slugs or [])}")}
    told = {singular(word) for word in words_of(product.description)}
    place = {singular(word) for word in words_of(shop)}
    met, score = 0, 0.0
    for word in wanted.words:
        ways = {singular(way) for way in ways_to_say(word)}
        if word in title:
            best = 10.0 + (2.0 if title[-1] == word else 0)
        elif ways & set(title):
            best = 7.0
        elif ways & filed or ways & place:
            best = 5.0
        elif word in told:
            best = 2.0
        elif len(word) > 3 and any(word in part for part in title):
            best = 4.0
        else:
            continue
        met += 1
        score += best
    return met, score + (product.rating or 0) * 0.3


def _has_colour(product: Product, colour: str) -> bool:
    options = {word for option in product.color_options or [] for word in words_of(option)}
    return bool(set(colour.split(" and ")) & (options | set(words_of(product.title))))


def _has_size(product: Product, size: str) -> bool:
    return any(size in {option.strip().lower(), *words_of(option)} for option in product.size_options or [])


def _vocabulary(db: Session) -> set[str]:
    rows = db.execute(select(Product.title, Product.category).where(customer_visible_product_filters()).limit(3000)).all()
    return {word for row in rows for part in row if part for word in words_of(part) if len(word) > 3}


def _respelt(db: Session, wanted: Wanted) -> tuple[Wanted, dict[str, str]]:
    """Words nobody uses on ODOS, taken as the nearest one somebody does."""
    known = _vocabulary(db)
    plain_known = {singular(word) for word in known}
    changed: dict[str, str] = {}
    for word in wanted.words:
        if len(word) < 4 or is_a_thing(word) or ways_to_say(word) & (known | plain_known):
            continue
        # People get the first letter right. Without that, "phone" becomes "honey".
        same_start = [other for other in plain_known if other[0] == word[0]]
        if near := difflib.get_close_matches(word, same_start, n=1, cutoff=0.8):
            changed[word] = near[0]
    return replace(wanted, words=tuple(dict.fromkeys(changed.get(word, word) for word in wanted.words))), changed


def _in_order(items: list[tuple[float, Product, AssistantProductRead]], sort: str | None):
    if sort == "cheap":
        return sorted(items, key=lambda item: (item[2].price, -item[0]))
    if sort == "dear":
        return sorted(items, key=lambda item: (-item[2].price, -item[0]))
    if sort == "rated":
        return sorted(items, key=lambda item: (-(item[1].rating or 0), -item[0]))
    if sort == "new":
        return sorted(items, key=lambda item: item[1].created_at, reverse=True)
    return sorted(items, key=lambda item: (-item[0], item[1].sort_order, item[1].title))


def _look(db: Session, wanted: Wanted, store_id: str | None) -> list[AssistantProductRead]:
    rows = _candidates(db, wanted, store_id)
    scored = [(*_fit(product, shop, wanted), product) for product, shop in rows]
    if wanted.words:
        # All of it, or nothing: a "red sofa" is not any sofa in a red shop.
        scored = [item for item in scored if item[0] == len(wanted.words)]
        # A mere mention in a description counts only when nothing is really that.
        named = [item for item in scored if item[1] >= _NAMED * len(wanted.words)]
        scored = named or (scored if len(wanted.words) > 1 else [])
    if wanted.colour:
        scored = [item for item in scored if _has_colour(item[2], wanted.colour)]
    if wanted.size:
        scored = [item for item in scored if _has_size(item[2], wanted.size)]
    ready = cards(db, [item[2] for item in scored])
    kept = [
        (score, product, card)
        for (_, score, product), card in zip(scored, ready, strict=True)
        if (wanted.low is None or card.price >= wanted.low)
        and (wanted.high is None or card.price <= wanted.high)
        and (not wanted.on_sale or (card.old_price and card.old_price > card.price))
    ]
    if wanted.sort == "popular":
        liked = {item.id: at for at, item in enumerate(list_catalog_products(db, placement="popular", limit=200))}
        return [item[2] for item in sorted(kept, key=lambda item: (liked.get(item[1].id, 999), -item[0]))]
    return [item[2] for item in _in_order(kept, wanted.sort)]


def find(db: Session, wanted: Wanted, *, store_id: str | None = None) -> Found:
    """What fits. When nothing does, what comes closest, and what was let go to find it."""
    wanted, read_as = _respelt(db, wanted) if wanted.words else (wanted, {})
    asked = wanted
    if wanted.cheaper:
        before = find(db, replace(wanted, cheaper=wanted.cheaper - 1, skip=0), store_id=store_id)
        if before.products:
            asked = replace(before.used, high=round(min(item.price for item in before.products) - 0.01, 2), sort="cheap")
            if hits := _look(db, asked, store_id):
                return Found(hits[wanted.skip : wanted.skip + PAGE], wanted, len(hits), (), read_as, asked)
            hits = _look(db, replace(before.used, sort="cheap"), store_id)
            return Found(hits[wanted.skip : wanted.skip + PAGE], wanted, len(hits), ("cheaper",), read_as, before.used)
        asked = replace(wanted, cheaper=0)
    hits = _look(db, asked, store_id)
    gave_up: tuple[str, ...] = ()
    if not hits:
        eased = [
            (("size",), {"size": None}), (("colour",), {"colour": None}), (("sale",), {"on_sale": False}),
            (("price",), {"low": None, "high": None, "sort": "cheap"}),
            (("colour", "price"), {"colour": None, "low": None, "high": None, "sort": "cheap"}),
        ]
        for name, change in eased:
            if all(getattr(asked, key) == value for key, value in change.items() if key != "sort"):
                continue
            hits = _look(db, replace(asked, **change), store_id)
            if hits:
                gave_up, asked = name, replace(asked, **change)
                break
    if not hits and len(wanted.words) > 1:
        # One word less at a time, the last one (usually the thing itself) kept longest.
        things = [word for word in wanted.words if is_a_thing(word)]
        for word in wanted.words:
            # "Shoes for men" without the shoes is not close.
            if things == [word]:
                continue
            fewer = replace(asked, words=tuple(other for other in wanted.words if other != word))
            hits = _look(db, fewer, store_id)
            if hits:
                gave_up, asked = ("words",), fewer
                break
    if not asked.words and not asked.sort:
        hits = _mixed(hits)
    return Found(hits[wanted.skip : wanted.skip + PAGE], wanted, len(hits), gave_up, read_as, asked)


def _mixed(items: list[AssistantProductRead]) -> list[AssistantProductRead]:
    """One of each kind in turn, so open requests like a gift don't show six of the same."""
    kinds: dict[str | None, list[AssistantProductRead]] = {}
    for item in items:
        kinds.setdefault(item.category, []).append(item)
    return [kind[at] for at in range(max(map(len, kinds.values()), default=0)) for kind in kinds.values() if at < len(kind)]


def product_named(db: Session, words: str, *, store_id: str | None = None, besides: set[str] | None = None) -> AssistantProductRead | None:
    from app.services.assistant_request import read

    wanted = read(words)
    if not wanted.words:
        return None
    hits = find(db, replace(wanted, low=None, high=None), store_id=store_id)
    if "words" in hits.gave_up:
        return None
    return next((item for item in hits.products if item.id not in (besides or set())), None)


def visible(db: Session, ids: list[str]) -> list[AssistantProductRead]:
    """These products, in this order, leaving out what can't be bought any more."""
    if not ids:
        return []
    rows = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids), customer_visible_product_filters()))}
    return cards(db, [rows[key] for key in dict.fromkeys(ids) if key in rows])


def like(db: Session, product: Product, *, limit: int = PAGE) -> list[AssistantProductRead]:
    """Others of the same kind, the nearest in price first."""
    word = next((w for w in reversed([singular(w) for w in words_of(product.title)]) if len(ways_to_say(w)) > 2), None)
    hits = _look(db, Wanted(words=(word,)), None) if word else []
    if len(hits) < 3 and product.category:
        same = list_catalog_products(db, category=product.category, limit=60)
        hits += [card for card in cards(db, same) if card.id not in {hit.id for hit in hits}]
    others = [hit for hit in hits if hit.id != product.id]
    return sorted(others, key=lambda item: abs(item.price - product.price))[:limit]


def compare(items: list[AssistantProductRead]) -> tuple[AssistantComparison, str]:
    """Side by side, and one sentence that decides something."""
    items = items[:3]

    def best(values: list[float | None], lowest: bool = False) -> int | None:
        real = [value for value in values if value]
        if len(real) < 2 or len(set(real)) == 1:
            return None
        return values.index(min(real) if lowest else max(real))

    prices = [float(item.price) for item in items]
    ratings = [item.rating or None for item in items]
    rows = [AssistantComparisonRow(label="Price", values=[money(price) for price in prices], best=best(prices, lowest=True))]
    if any(ratings):
        rows.append(AssistantComparisonRow(label="Rating", values=[f"{r:.1f}" if r else "None yet" for r in ratings], best=best(ratings)))
    for label, options in (("Colours", "color_options"), ("Sizes", "size_options")):
        listed = [getattr(item, options) or [] for item in items]
        if any(listed):
            rows.append(AssistantComparisonRow(label=label, values=[", ".join(names[:5]) or "One only" for names in listed]))
    rows.append(AssistantComparisonRow(label="In stock", values=[f"{item.stock} left" if (item.stock or 0) < 6 else "Yes" for item in items]))
    if any(item.is_negotiable for item in items):
        rows.append(AssistantComparisonRow(label="Takes offers", values=["Yes" if item.is_negotiable else "No" for item in items]))
    rows.append(AssistantComparisonRow(label="Shop", values=[item.store_name or "ODOS shop" for item in items]))

    cheapest = items[prices.index(min(prices))]
    words = (
        f"They cost the same, {money(prices[0])}." if len(set(prices)) == 1
        else f"**{cheapest.title}** costs the least, at {money(min(prices))}, {money(max(prices) - min(prices))} less than {'the other' if len(items) == 2 else 'the dearest'}."
    )
    top = best(ratings)
    if top is not None:
        words += f" **{items[top].title}** has the best rating, {ratings[top]:.1f}." if items[top] is not cheapest else f" It also has the best rating, {ratings[top]:.1f}."
    return AssistantComparison(product_ids=[item.id for item in items], rows=rows), words


def shops(db: Session, words: tuple[str, ...], *, limit: int = PAGE) -> list[AssistantStoreRead]:
    statement = (
        select(Store, Market.title)
        .outerjoin(Market, Store.market_slug == Market.slug)
        .where(
            Store.is_active.is_(True), Store.status == "active", Store.is_on_vacation.is_(False),
            # A shop with nothing on its shelves is no help.
            Store.id.in_(select(Product.store_id).where(customer_visible_product_filters())),
        )
        .order_by(Store.sort_order, Store.title)
    )
    found: list[tuple[float, Store, str | None]] = []
    for store, market in db.execute(statement.limit(300)).all():
        about = {singular(word) for word in words_of(f"{store.title} {store.category} {store.city} {store.address} {market} {store.description}")}
        met = sum(bool({singular(way) for way in ways_to_say(word)} & about) for word in words)
        if not words or met == len(words):
            found.append(((store.rating or 0), store, market))
    found.sort(key=lambda item: -item[0])
    return [
        AssistantStoreRead(
            id=store.id, title=store.title, category=store.category, image_url=store.image_url, image_key=store.image_key,
            market_slug=store.market_slug, market_title=market, rating=store.rating,
        )
        for _, store, market in found[:limit]
    ]
