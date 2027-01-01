"""What a shopper's sentence asks for: the thing, its colour and size, the money, and the order to show it in.

Plain words in, plain values out. Nothing here reads the database or calls anyone.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

COLOURS = {
    "black", "white", "red", "blue", "green", "yellow", "orange", "pink", "purple", "brown", "grey",
    "gold", "silver", "cream", "beige", "navy", "maroon", "peach", "ivory", "burgundy", "nude", "wine",
}
COLOUR_NAMES = {"gray": "grey", "golden": "gold"}

#: Words that carry no information about what is wanted.
FILLER = {
    "yes", "no", "yeah", "come", "comes", "coming", "use", "long", "wait", "fine", "sure", "mine", "work", "works", "different", "every",
    "take", "takes", "bring", "tonight", "tomorrow", "week", "soon", "urgent", "original", "real", "kind", "type", "types", "sort",
    "first", "second", "third", "fourth", "fifth", "last", "1st", "2nd", "3rd",
    "a", "about", "above", "accra's", "affordable", "also", "am", "an", "and", "another", "any", "anything",
    "app", "are", "area", "around", "ask", "asking", "at", "available", "be", "below", "best", "between",
    "budget", "but", "buy", "by", "can", "carry", "cedi", "cedis", "cheap", "cheaper", "cheapest", "close",
    "color", "colors", "colour", "colours", "cost", "costs", "could", "currently", "deal", "deals", "dear",
    "did", "discount", "discounted", "discounts", "do", "does", "don't", "dont", "else", "expensive", "find",
    "fit", "flash", "for", "from", "get", "gh", "ghc", "ghs", "gh₵", "give", "go", "going", "good", "got",
    "great", "had", "has", "have", "hello", "help", "here", "hey", "hi", "how", "i", "i'd", "i'm", "idea",
    "ideas", "if", "im", "in", "inexpensive", "instead", "is", "it", "it's", "item", "items", "its", "just",
    "kindly", "know", "latest", "least", "less", "let", "let's", "lets", "like", "look", "looking", "love",
    "luxury", "made", "make", "many", "match", "max", "maximum", "may", "maybe", "me", "might", "min",
    "minimum", "more", "most", "much", "my", "near", "nearby", "need", "new", "newest", "next", "nice", "not", "now", "odos", "of", "offer", "offers", "ok", "okay", "on", "one", "ones", "only", "or", "order",
    "other", "others", "over", "people", "perhaps", "person", "please", "pls", "plz", "popular", "price",
    "priced", "prices", "pricey", "product", "products", "promo", "purchase", "quality", "question", "rated",
    "rating", "really", "recent", "recommend", "recommendation", "recommended", "reduced", "reviews", "right",
    "sale", "sales", "same", "search", "see", "sell", "selling", "sells", "shall", "shop", "shopping", "shops",
    "should", "show", "similar", "size", "sizes", "so", "sold", "some", "somebody", "someone", "something",
    "still", "stock", "store", "stores", "suggest", "suggestion", "suggestions", "tell", "than", "that", "the",
    "them", "then", "there", "these", "they", "thing", "things", "think", "this", "those", "to", "today", "too",
    "top", "trending", "under", "up", "upto", "us", "very", "want", "was", "we", "wear", "what", "what's",
    "whats", "when", "where", "which", "who", "will", "with", "within", "without", "would", "you", "your", "₵",
}

#: Who a present is for. It narrows nothing by itself: shops don't label products this way.
GIFT_WORDS = {
    "gift", "gifts", "present", "presents", "birthday", "anniversary", "wedding", "valentine", "christmas", "xmas",
    "mum", "mom", "mother", "mothers", "dad", "father", "wife", "husband", "girlfriend", "boyfriend", "sister",
    "brother", "friend", "boss", "girl", "boy", "surprise",
}

#: One idea, said several ways. Every word in a row finds the others.
SAME_IDEA = [
    {"dress", "gown", "maxi", "midi", "frock"},
    {"shirt", "tee", "tshirt", "top", "blouse", "sleeves"},
    {"trousers", "pants", "jeans", "joggers"},
    {"shoe", "shoes", "sneaker", "sneakers", "trainers", "heels", "sandals", "slippers", "footwear", "loafers"},
    {"bag", "handbag", "purse", "backpack", "tote"},
    {"sofa", "couch", "settee", "sectional"},
    {"chair", "seat", "stool", "armchair"},
    {"lamp", "light", "lighting", "lantern", "chandelier"},
    {"vase", "pot", "planter"},
    {"plant", "flower", "palm"},
    {"cup", "cups", "mug", "espresso", "tea", "coffee", "teaset"},
    {"statue", "sculpture", "figurine", "ornament", "bust"},
    {"lotion", "cream", "moisturizer", "moisturiser", "moisture"},
    {"soap", "wash", "shower", "gel", "scrub"},
    {"perfume", "fragrance", "scent", "cologne"},
    {"phone", "smartphone", "iphone", "samsung", "mobile"},
    {"laptop", "computer", "macbook"},
    {"earphones", "headphones", "earbuds", "airpods", "headset"},
    {"watch", "wristwatch", "smartwatch"},
    {"wig", "hair", "weave", "braids"},
    {"kente", "ankara", "kaba", "fabric", "african"},
    {"fridge", "refrigerator", "freezer"},
    {"decor", "decoration", "decorative"},
]
#: A word for a whole aisle, and the aisles it may be filed under.
AISLES = {
    "clothes": ["dress", "shirt", "trousers", "fashion"], "clothing": ["dress", "shirt", "trousers", "fashion"],
    "outfit": ["dress", "shirt", "fashion"], "skincare": ["lotion", "cream", "soap", "skin"],
    "makeup": ["cosmetics", "lipstick", "beauty"], "furniture": ["furniture", "sofa", "chair", "table", "bed"],
    "electronics": ["electronics", "phone", "laptop", "speaker", "gadget"],
}

#: The same work, asked for by the person, the job or what is broken.
SAME_WORK = [
    {"tailor", "seamstress", "dressmaker", "sewing", "sew", "alteration", "alterations", "measure"},
    {"plumber", "plumbing", "sink", "pipe", "pipes", "leak", "toilet", "tap"},
    {"electrician", "electrical", "wiring", "socket"},
    {"cleaner", "cleaning", "housekeeping"},
    {"barber", "haircut", "barbering"},
    {"hairdresser", "braider", "braiding", "braids", "hairstylist", "hair"},
    {"painter", "painting"},
    {"carpenter", "carpentry", "assembly", "hanging"},
    {"tutor", "teacher", "lesson", "lessons", "tutoring", "class"},
    {"photographer", "photography", "photoshoot", "videographer"},
    {"makeup", "glam"},
    {"stylist", "styling", "style"},
    {"decorator", "decoration", "interior"},
    {"caterer", "catering", "cook", "chef"},
]

SERVICE_WORDS = {
    "service", "services", "plumber", "plumbing", "electrician", "carpenter", "tailor", "seamstress", "barber",
    "hairdresser", "braider", "makeup artist", "photographer", "videographer", "cleaner", "cleaning", "painter",
    "mechanic", "tutor", "teacher", "lesson", "lessons", "caterer", "catering", "decorator", "dj", "mc", "repair",
    "repairs", "repairer", "installation", "assembly", "technician", "gardener", "nail tech", "massage", "alteration",
    "alterations", "sewing", "fitting", "styling", "stylist", "designer", "developer", "driver", "laundry", "mover",
}

_NUMBER = r"(\d{1,3}(?:,\d{3})+|\d{1,9}(?:\.\d{1,2})?)\s*(k\b|thousand\b)?"
_MONEY = rf"(?:gh\s?₵|ghs|ghc|gh|₵)?\s*{_NUMBER}"
_BETWEEN = re.compile(rf"\b(?:between|from)\s+{_MONEY}\s*(?:and|to|-|–)\s*{_MONEY}")
_UNDER = re.compile(
    rf"(?:\bunder|\bbelow|\bless than|\bnot more than|\bmax(?:imum)?(?: of)?|\bup ?to|\bwithin|\bat most|"
    rf"\bbudget (?:is|of)?|\bi have(?: only)?)\s*{_MONEY}"
)
_OVER = re.compile(rf"(?:\babove|\bover|\bmore than|\bat least|\bmin(?:imum)?(?: of)?|\bfrom)\s*{_MONEY}")
_ABOUT = re.compile(rf"\b(?:about|around|roughly)\s*(?:gh\s?₵|ghs|ghc|₵)\s*{_NUMBER}")
_BARE = re.compile(rf"(?:gh\s?₵|ghs|ghc|₵)\s*{_NUMBER}|{_NUMBER}\s*(?:cedis?|ghs)\b")
_SIZE = re.compile(r"\bsizes?\s+([a-z0-9]{1,5})\b|\b(xxs|xs|xl|xxl|xxxl|2xl|3xl|small|medium|large)\b")
SIZES = {"small": "s", "medium": "m", "large": "l", "2xl": "xxl", "3xl": "xxxl"}


@dataclass(frozen=True)
class Wanted:
    """What to look for. Each of `ideas` must be met; any word in one meets it."""

    words: tuple[str, ...] = ()
    low: float | None = None
    high: float | None = None
    #: One, or several joined with "and": any of them will do.
    colour: str | None = None
    size: str | None = None
    on_sale: bool = False
    gift: bool = False
    #: None: what fits best. Or cheap, dear, rated, new, popular.
    sort: str | None = None
    #: How many times they asked for less than the cheapest one just shown.
    cheaper: int = 0
    #: The next ones, after this many.
    skip: int = 0
    asked_for_more: bool = field(default=False, compare=False)
    #: The thing as the person put it, to say it back.
    typed: str = field(default="", compare=False)

    @property
    def narrowed(self) -> bool:
        return bool(
            self.low or self.high or self.colour or self.size or self.on_sale or self.sort or self.cheaper
            or self.asked_for_more
        )


def plain(text: str | None) -> str:
    cleaned = (text or "").lower().replace("’", "'").replace("t-shirt", "tshirt").replace("t shirt", "tshirt")
    return re.sub(r"\s+", " ", cleaned).strip()


def words_of(text: str | None) -> list[str]:
    # "Today's" is about today.
    found = (re.sub(r"(?<=[a-z]{3})'s?$", "", word.strip("'")) for word in re.findall(r"[a-z0-9']+", plain(text)))
    return [word for word in found if word]


def plural(word: str) -> str:
    if singular(word) != word or word.endswith("s") and not word.endswith("ss"):
        return word
    if word.endswith("y") and word[-2:-1] not in "aeiou":
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("s", "sh", "ch", "x")) else "s")


def has(text: str, *phrases: str) -> bool:
    """Whole words only, so "art" is not found in "cart"."""
    return any(re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) for phrase in phrases)


def _amount(number: str | None, thousand: str | None) -> float | None:
    if not number:
        return None
    return float(number.replace(",", "")) * (1000 if thousand else 1)


def _money(text: str) -> tuple[float | None, float | None, str]:
    """The least and the most, and the sentence without them."""
    for pattern, kind in ((_BETWEEN, "both"), (_UNDER, "high"), (_ABOUT, "about"), (_OVER, "low"), (_BARE, "high")):
        found = pattern.search(text)
        if not found:
            continue
        rest = text[: found.start()] + " " + text[found.end() :]
        groups = found.groups()
        first = _amount(groups[0], groups[1]) or _amount(*groups[2:4] if len(groups) > 2 else (None, None))
        if first is None:
            continue
        if kind == "both":
            second = _amount(groups[2], groups[3]) or first
            return min(first, second), max(first, second), rest
        if kind == "about":
            return round(first * 0.75, 2), round(first * 1.25, 2), rest
        return (first, None, rest) if kind == "low" else (None, first, rest)
    return None, None, text


def singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _sort(text: str) -> str | None:
    if has(text, "cheapest", "lowest price", "most affordable", "cheap", "affordable", "inexpensive", "budget"):
        return "cheap"
    if has(text, "most expensive", "highest price", "premium", "high end"):
        return "dear"
    if has(text, "best rated", "top rated", "highest rated", "best reviewed", "best reviews"):
        return "rated"
    if has(text, "newest", "latest", "new arrivals", "just in", "new in", "what's new", "whats new"):
        return "new"
    if has(text, "popular", "trending", "best selling", "bestseller", "best sellers", "bestsellers", "most bought"):
        return "popular"
    return None


def read(message: str) -> Wanted:
    text = plain(message)
    low, high, rest = _money(text)
    size = None
    if found := _SIZE.search(rest):
        size = found.group(1) or found.group(2)
        # "what sizes do you have": a question about sizes, not one of them.
        if found.group(1) and found.group(1) in FILLER | {"do", "are"}:
            size = None
        else:
            size = SIZES.get(size, size)
            rest = rest[: found.start()] + " " + rest[found.end() :]
    kept: list[str] = []
    raw: list[str] = []
    colours: list[str] = []
    gift = False
    for word in words_of(rest):
        name = COLOUR_NAMES.get(word, word)
        if name in COLOURS:
            colours.append(name)
        elif word in GIFT_WORDS or singular(word) in GIFT_WORDS:
            gift = True
        elif word not in FILLER and singular(word) not in FILLER and not word.isdigit() and len(word) > 1:
            kept.append(singular(word))
            raw.append(word)
    more = has(text, "show more", "more options", "more like", "see more", "anything else", "what else", "other options", "next") or (
        text in {"more", "more please", "others", "another", "another one"}
    )
    cheaper = has(text, "cheaper", "less expensive", "too expensive", "too much", "lower price", "reduce the price")
    return Wanted(
        words=tuple(dict.fromkeys(kept)),
        low=low,
        high=high,
        colour=" and ".join(dict.fromkeys(colours)) or None,
        size=size,
        on_sale=has(text, "deal", "deals", "offers", "sale", "flash sale", "discount", "discounts", "discounted", "promo", "reduced"),
        gift=gift,
        sort=None if cheaper else _sort(text),
        cheaper=int(cheaper),
        asked_for_more=more,
        typed=_as_typed(text, raw),
    )


def _as_typed(text: str, raw: list[str]) -> str:
    """From the first word that matters to the last: "shoes for men"."""
    if not raw:
        return ""
    start, end = text.find(raw[0]), text.rfind(raw[-1])
    return text[start : end + len(raw[-1])] if 0 <= start <= end and end - start < 60 else " ".join(raw)


def combine(earlier: Iterable[str], message: str, page: int) -> Wanted:
    """The request as it stands now. "In black" and "under 200" narrow what was asked before; a new thing starts over."""
    now = read(message)
    afresh = has(plain(message), "today's deals", "deals today", "what deals", "what's new", "whats new", "new arrivals", "just in")
    if now.words or now.gift or afresh or not now.narrowed:
        return now
    standing: Wanted | None = None
    for said in earlier:
        was = read(said)
        if was.words or was.gift or standing is None:
            standing = was
        elif was.narrowed:
            standing = _narrow(standing, was, page)
    return now if standing is None else _narrow(standing, now, page)


def _narrow(standing: Wanted, now: Wanted, page: int) -> Wanted:
    if now.asked_for_more and not (now.colour or now.high or now.low or now.size or now.sort or now.cheaper):
        return replace(standing, skip=standing.skip + page, asked_for_more=True)
    return replace(
        standing,
        low=now.low if now.low is not None or now.high is not None else standing.low,
        high=now.high if now.high is not None or now.low is not None else standing.high,
        colour=now.colour or standing.colour,
        size=now.size or standing.size,
        on_sale=now.on_sale or standing.on_sale,
        sort=now.sort or standing.sort,
        # "Best rated" after "cheaper" is a new order to show them in, not cheaper still.
        cheaper=0 if now.sort else standing.cheaper + now.cheaper,
        skip=0,
        asked_for_more=False,
    )


def is_a_thing(word: str) -> bool:
    """A word known to name something people buy, so it is neither misspelt nor beside the point."""
    return len(ways_to_say(word)) > 2


def ways_to_say(word: str) -> set[str]:
    """The word, and others for the same thing."""
    found = {word, singular(word)}
    for group in SAME_IDEA:
        if found & (group | {singular(item) for item in group}):
            found |= group
    found.update(AISLES.get(word, ()))
    return found
