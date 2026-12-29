"""What a shopper pays for delivery, by how far it really travels.

Four bands, not a price per kilometre: people remember "GH₵16 to you", and the
price doesn't twitch when the pin moves a street. Two speeds: `day` goes with a
rider's whole run and is the cheap, normal choice; `fast` is a rider setting off
for one shopper.

Shops close to each other are collected by one ODOS rider in one trip, so the
shopper pays one band (the farthest shop's) and a little for each extra stop.
A shop on its own looks after its own delivery and keeps the fee, or hands it to
ODOS (Store.delivery_mode, or one tap on the order).

Whoever gives delivery away pays for it: a shop's free delivery comes off that
shop's payout, and ODOS's own offer (`odos_free_delivery`) is ODOS's cost.

Past the last band this module steps aside: the shop sends it by bus or parcel
at the platform's flat fee.

Only clients that ask for `pricing: "distance"` get these prices. Older ones keep
the flat fees they show (package_pricing_service).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import DeliveryZone, Product, Store
from app.services.delivery_service import (
    ACCRA_TZ,
    DeliveryConfig,
    DeliveryOption,
    get_delivery_config,
    get_delivery_settings_row,
)
from app.services.delivery_zone_service import haversine_km, resolve_zone, road_distance_km
from app.services.package_pricing_service import PackageGroup, PackageQuote

DAY, FAST, COLLECT = "economy", "same_day", "collect"
Pin = tuple[float, float]

DEFAULT_BANDS = (
    {"up_to_km": 3.0, "day": 12.0, "fast": 18.0},
    {"up_to_km": 7.0, "day": 16.0, "fast": 25.0},
    {"up_to_km": 12.0, "day": 20.0, "fast": 34.0},
    {"up_to_km": 20.0, "day": 28.0, "fast": 48.0},
)

#: One rider, one trip: at most this many shops, each this close (by road) to another.
SHOPS_PER_TRIP = 3
SHOPS_WITHIN_KM = 6.0
#: A car or van instead of a motorbike. All of it goes to the rider.
LARGE_ITEM_EXTRA = 10.0
#: When riders set off for day deliveries, and the promise shoppers read.
DAY_WINDOW = "2pm to 7pm"
#: Fast delivery for a shop that never set its opening hours.
USUAL_HOURS = (time(8), time(18))
WEEKDAY_KEYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclass(frozen=True)
class DistanceTerms:
    bands: tuple[dict, ...] = DEFAULT_BANDS
    extra_shop_fee: float = 6.0
    day_cutoff_hour: int = 12
    odos_free_over: float | None = None
    collect_enabled: bool = True

    @property
    def reach_km(self) -> float:
        return float(self.bands[-1]["up_to_km"])

    def price(self, km: float, method: str) -> float | None:
        speed = "fast" if method == FAST else "day"
        return next((float(b[speed]) for b in self.bands if km <= float(b["up_to_km"])), None)

    def badge(self, store: Store) -> str | None:
        """What a shop card may promise: the shop's own offer, or ODOS's while it runs."""
        if self.lowest_fee(store) == 0:
            return "Free delivery"
        limits = [x for x in (store.free_delivery_threshold, self.odos_free_over) if x is not None]
        return f"Free over GH₵{min(limits):.0f}" if limits else None

    def lowest_fee(self, store: Store) -> float:
        """The least a shopper could be asked, before we know where they live."""
        if store.free_delivery_threshold is not None and store.free_delivery_threshold <= 0:
            return 0.0
        own = store.delivery_fee_economy
        return round(float(self.bands[0]["day"] if own is None else own), 2)


@dataclass(frozen=True)
class DistanceQuote:
    options: list[DeliveryOption]
    method: str
    packages: list[PackageQuote]
    #: Which ODOS trip collects each package, in order; None: the shop's own.
    trip_groups: list[int | None]
    distances: list[float | None]
    deliver_on: date | None
    needs_pin: bool = False
    total: float = field(default=0.0)


def distance_terms(db: Session) -> DistanceTerms | None:
    """None while an admin has distance prices switched off."""
    row = get_delivery_settings_row(db)
    if not row.distance_pricing:
        return None
    bands = tuple(sorted(row.distance_bands or DEFAULT_BANDS, key=lambda b: float(b["up_to_km"])))
    return DistanceTerms(
        bands=bands,
        extra_shop_fee=float(row.extra_shop_fee),
        day_cutoff_hour=int(row.day_cutoff_hour),
        odos_free_over=float(row.free_shipping_threshold) if row.odos_free_delivery else None,
        collect_enabled=bool(row.collect_enabled),
    )


# --------------------------------------------------------------------------
# Opening hours
# --------------------------------------------------------------------------


def _clock(value: str | None) -> time | None:
    try:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        return None


def open_hours(store: Store | None, day: date) -> tuple[time, time] | None:
    """When this shop is open that day, or None. A shop that never said is taken
    to keep usual hours, closed on Sundays."""
    if store is not None and store.is_on_vacation:
        return None
    entry = ((store.business_hours if store is not None else None) or {}).get(WEEKDAY_KEYS[day.weekday()])
    if not isinstance(entry, dict):
        return None if day.weekday() == 6 else USUAL_HOURS
    opens, closes = _clock(entry.get("open")), _clock(entry.get("close"))
    if entry.get("closed") or opens is None or closes is None or closes <= opens:
        return None
    return opens, closes


def delivery_day(stores: list[Store | None], terms: DistanceTerms, now: datetime) -> date | None:
    """The first day every shop can have it packed by the cut-off. Riders' runs
    don't go out on Sundays."""
    day = now.date() + timedelta(days=0 if now.hour < terms.day_cutoff_hour else 1)
    for _ in range(14):
        hours = [open_hours(store, day) for store in stores]
        if day.weekday() != 6 and all(h and h[0].hour < terms.day_cutoff_hour for h in hours):
            return day
        day += timedelta(days=1)
    return None


def day_label(day: date | None, today: date) -> str:
    if day is None:
        return "When the shop reopens"
    if day == today:
        return "Today"
    return "Tomorrow" if day == today + timedelta(days=1) else f"{day:%A} {day.day} {day:%b}"


# --------------------------------------------------------------------------
# Who collects what
# --------------------------------------------------------------------------


def _pin(store: Store | None) -> Pin | None:
    if store is None or store.latitude is None or store.longitude is None:
        return None
    return store.latitude, store.longitude


def _km(a: Pin, b: Pin) -> float:
    return float(road_distance_km(*a, *b))


def plan_trips(db: Session, stores: list[Store | None], home: Pin | None, reach_km: float) -> list[int | None]:
    """Group shops one rider can collect from in one go. A shop with nobody near
    it, no map pin, or too far from the shopper, stays on its own (None)."""
    plan: list[int | None] = [None] * len(stores)
    if len(stores) < 2 or home is None or not settings.courier_dispatch_enabled:
        return plan
    able = {}
    for index, store in enumerate(stores):
        pin = _pin(store)
        if pin and _km(pin, home) <= reach_km and resolve_zone(db, *pin) is not None:
            able[index] = pin
    number = 0
    while able:
        # From the farthest shop inwards: that one sets the price.
        first = max(able, key=lambda i: (_km(able[i], home), -i))
        trip = {first: able.pop(first)}
        while able and len(trip) < SHOPS_PER_TRIP:
            gap, nearest = min((min(_km(pin, p) for p in trip.values()), i) for i, pin in able.items())
            if gap > SHOPS_WITHIN_KM:
                break
            trip[nearest] = able.pop(nearest)
        if len(trip) > 1:
            number += 1
            for index in trip:
                plan[index] = number
    return plan


# --------------------------------------------------------------------------
# Prices
# --------------------------------------------------------------------------


def split_evenly(amount: float, parts: int) -> list[float]:
    """In whole pesewas, adding up exactly."""
    pesewas = round(amount * 100)
    each, left = divmod(pesewas, parts)
    return [(each + (1 if i < left else 0)) / 100 for i in range(parts)]


def _shop_gives_it(group: PackageGroup) -> bool:
    """The shop's own free delivery: never ODOS's threshold standing in for it."""
    limit = group.store.free_delivery_threshold if group.store is not None else None
    return limit is not None and group.items_subtotal >= limit


def _to_free(group: PackageGroup, fee: float) -> float | None:
    limit = group.store.free_delivery_threshold if group.store is not None else None
    return round(limit - group.items_subtotal, 2) if fee > 0 and limit else None


def _shops_own_fee(group: PackageGroup, method: str) -> float | None:
    if group.store is None:
        return None
    own = group.store.delivery_fee_same_day if method == FAST else group.store.delivery_fee_economy
    return None if own is None else float(own)


def _quote(group: PackageGroup, price: float, asked: float | None = None) -> PackageQuote:
    """`price` is what the trip is worth; `asked` what the shop chose to charge."""
    fee = price if asked is None else asked
    waived = _shop_gives_it(group)
    fee = 0.0 if waived else round(fee, 2)
    return PackageQuote(
        vendor_user_id=group.vendor_user_id,
        store_id=group.store_id,
        store_name=group.store_name,
        items_subtotal=round(float(group.items_subtotal), 2),
        delivery_fee=fee,
        fee_waived=waived,
        free_threshold=float((group.store.free_delivery_threshold if group.store else None) or 0),
        amount_to_free_delivery=_to_free(group, fee),
        # Only taken from the shop when an ODOS rider makes the trip.
        shop_delivery_share=round(max(price - fee, 0.0), 2),
    )


def _price_packages(
    groups: list[PackageGroup], plan: list[int | None], kms: list[float | None], large: list[bool],
    method: str, terms: DistanceTerms, config: DeliveryConfig,
) -> list[PackageQuote] | None:
    """None when this method can't reach every package."""
    if method == COLLECT:
        return [replace(_quote(g, 0.0), fee_waived=False, amount_to_free_delivery=None) for g in groups]
    quotes: list[PackageQuote | None] = [None] * len(groups)
    for number in sorted({n for n in plan if n is not None}):
        members = [i for i, n in enumerate(plan) if n == number]
        price = terms.price(max(kms[i] for i in members), method)
        if price is None:
            return None
        price += terms.extra_shop_fee * (len(members) - 1)
        price += LARGE_ITEM_EXTRA if any(large[i] for i in members) else 0.0
        for index, share in zip(members, split_evenly(price, len(members)), strict=True):
            quotes[index] = _quote(groups[index], share)
    for index, group in enumerate(groups):
        if quotes[index] is not None:
            continue
        price = terms.price(kms[index], method) if kms[index] is not None else None
        own = _shops_own_fee(group, method)
        if price is None:
            if method == FAST:
                return None
            quotes[index] = _quote(group, config.economy_fee, own)
            continue
        price += LARGE_ITEM_EXTRA if large[index] else 0.0
        carried_by_shop = (getattr(group.store, "delivery_mode", None) or "own") == "own"
        asked = own if own is None or carried_by_shop else min(own, price)
        quotes[index] = _quote(group, price, asked)
    if terms.odos_free_over is not None and sum(g.items_subtotal for g in groups) >= terms.odos_free_over:
        # ODOS's own offer, so nothing is taken from the shops for it either.
        quotes = [replace(q, delivery_fee=0.0, fee_waived=True, shop_delivery_share=0.0) for q in quotes]
    return quotes


def _why_no_fast(
    db: Session, stores: list[Store | None], quotes, config: DeliveryConfig, now: datetime
) -> str | None:
    if quotes is None:
        return "Too far for a rider to bring it right away"
    if any(store is not None and not store.same_day_delivery_enabled for store in stores):
        return "One of these shops doesn't offer it" if len(stores) > 1 else "This shop doesn't offer it"
    for store in stores:
        pin = _pin(store)
        zone = resolve_zone(db, *pin) if pin else None
        if isinstance(zone, DeliveryZone) and zone.fast_paused:
            return zone.pause_reason or "Paused for now to keep riders safe"
        hours = open_hours(store, now.date())
        if hours is None or now.time() >= hours[1]:
            return "The shop is closed for today"
        if now.time() < hours[0]:
            return f"The shop opens at {hours[0]:%H:%M}"
    return None


def quote_by_distance(
    db: Session,
    groups: list[PackageGroup],
    *,
    method: str,
    pin: Pin | None,
    product_ids: list[str],
    terms: DistanceTerms,
    config: DeliveryConfig | None = None,
    now: datetime | None = None,
) -> DistanceQuote:
    config = config or get_delivery_config(db)
    now = (now or datetime.now(ACCRA_TZ)).astimezone(ACCRA_TZ)
    stores = [g.store for g in groups]
    pins = [_pin(s) for s in stores]
    kms = [None if pin is None or p is None else _km(p, pin) for p in pins]
    big_shops = set(
        db.scalars(
            select(Product.store_id).where(Product.id.in_(product_ids), Product.package_size == "large")
        )
    )
    large = [g.store_id in big_shops for g in groups]
    plan = plan_trips(db, stores, pin, terms.reach_km)
    needs_pin = pin is None and any(pins)

    day = delivery_day(stores, terms, now)
    near = all(km is not None and km <= terms.reach_km for km in kms)
    note = _who_brings_it(plan)
    options, priced = [], {}

    def add(option_id: str, title: str, subtitle: str, eta: str, reason: str | None = None) -> None:
        quotes = priced.get(option_id)
        amount = round(sum(q.delivery_fee for q in quotes), 2) if quotes else 0.0
        options.append(
            DeliveryOption(
                id=option_id, title=title, subtitle=reason or subtitle, eta=eta, amount=amount,
                available=reason is None, unavailable_reason=reason,
                badge="Free" if reason is None and amount <= 0 and option_id != COLLECT else None,
            )
        )

    for option_id in (DAY, FAST, COLLECT):
        priced[option_id] = _price_packages(groups, plan, kms, large, option_id, terms, config)
    if near:
        add(DAY, "Day delivery", note, f"{day_label(day, now.date())}, {DAY_WINDOW}",
            None if day else "The shop isn't taking orders right now")
    else:
        add(DAY, config.economy_title, "Sent by the shop, by rider, bus or parcel", config.economy_eta)
    if config.same_day_enabled and near:
        add(FAST, "Fast delivery", "A rider sets off as soon as it's packed", "Today",
            _why_no_fast(db, stores, priced[FAST], config, now))
    if terms.collect_enabled and len(groups) == 1 and stores[0] is not None and stores[0].address:
        add(COLLECT, "Collect it yourself", f"From {groups[0].store_name or 'the shop'}, {stores[0].address}",
            "When it's packed")

    chosen = next((o for o in options if o.id == method and o.available), None) or next(
        (o for o in options if o.available), options[0]
    )
    packages = priced[chosen.id] or []
    return DistanceQuote(
        options=options,
        method=chosen.id,
        packages=packages,
        trip_groups=[None] * len(groups) if chosen.id == COLLECT else plan,
        distances=kms,
        deliver_on=day if chosen.id == DAY and near else now.date() if chosen.id == FAST else None,
        needs_pin=needs_pin,
        total=round(sum(q.delivery_fee for q in packages), 2),
    )


def _who_brings_it(plan: list[int | None]) -> str:
    trips = len({n for n in plan if n is not None}) + sum(1 for n in plan if n is None)
    if len(plan) == 1:
        return "Brought to your door"
    return "Everything together, in one visit" if trips == 1 else f"In {trips} visits, the shops are far apart"


def price_from(db: Session, store: Store, pin: Pin) -> float | None:
    """ "GH₵12 to you", for a product page."""
    terms, shop = distance_terms(db), _pin(store)
    if terms is None or shop is None or haversine_km(*shop, *pin) > terms.reach_km:
        return None
    if store.free_delivery_threshold is not None and store.free_delivery_threshold <= 0:
        return 0.0
    own = store.delivery_fee_economy
    return float(own) if own is not None else terms.price(_km(shop, pin), DAY)
