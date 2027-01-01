"""How ODOS works, for the Assistant. The facts are the help pages' (the app's `constants/faqContent.ts` and the
website's `libs/faq-content.ts`): if one changes, change all three."""

from __future__ import annotations

from dataclasses import dataclass

from app.services.assistant_request import has, singular, words_of

ACCOUNT = "/screens/profileScreens/Account"
HELP = "/screens/profileScreens/helpAndSupport/GetHelp"


@dataclass(frozen=True)
class Fact:
    #: Groups of words. Each group must be met by one of its words.
    asks: tuple[tuple[str, ...], ...]
    answer: str
    button: tuple[str, str] | None = None
    next: tuple[str, ...] = ()


FACTS: tuple[Fact, ...] = (
    Fact((("track", "follow", "see"), ("order", "rider", "delivery", "parcel")),
         "Open **Orders** in your account and choose the order. You'll see where it is, and when an ODOS rider has it you can watch them on the map.",
         ("My orders", "/screens/profileScreens/orders"), ("Where is my order?",)),
    Fact((("fee", "cost", "much", "charge", "price", "calculated"), ("delivery", "shipping", "deliver")),
         "Delivery depends on how far you are from the shop and how soon you want it. You always see the exact fee at checkout, before you pay.",
         ("Go to cart", "/(root)/(tabs)/cart"), ("What delivery options are there?",)),
    Fact((("delivery", "deliver", "shipping", "send", "ship"),
          ("kumasi", "tamale", "takoradi", "tema", "kasoa", "accra", "cape coast", "ho", "sunyani", "koforidua", "region", "town", "area", "outside", "where", "my place")),
         "Put your address in at checkout. You see at once how it can reach you, what it costs and the day, before you pay anything.",
         ("My addresses", f"{ACCOUNT}/Addresses"), ("What delivery options are there?",)),
    Fact((("delivery", "deliver", "shipping", "arrive"),),
         "There are two ways. **Day delivery** comes on a rider's afternoon round, on the day shown at checkout. **Fast delivery** sets off as soon as your order is packed, where it's available. "
         "You can also collect an order from one shop for free, where the shop offers it.",
         None, ("How much is delivery?", "Can I collect it myself?")),
    Fact((("collect", "pickup", "pick"), ("order", "it", "myself", "shop", "up", "collect")),
         "Yes, where the shop offers it. When everything in your cart is from one shop, you can choose to collect it at checkout. It's free, and you give the shop your code when you take it.",
         None, ("What delivery options are there?",)),
    Fact((("code",), ("rider", "delivery", "order", "door", "give", "share")),
         "Your order has a 4-digit code. Give it to the rider only when your order is in your hands. It proves you have it, so never share it before then.",
         ("My orders", "/screens/profileScreens/orders")),
    Fact((("momo", "mobile", "card", "pay", "payment", "visa", "mastercard", "telecel", "airteltigo"), ("how", "can", "accept", "method", "pay", "way", "fail", "declined", "options")),
         "You can pay by mobile money, by card, or from your ODOS wallet when it covers the order. ODOS adds no extra fee for paying by card.",
         ("Go to cart", "/(root)/(tabs)/cart"), ("Is my money safe?", "What is my wallet balance?")),
    Fact((("cash",), ("delivery", "pay", "cash")),
         "ODOS doesn't take cash on delivery. You pay in the app by mobile money, card or wallet, and ODOS holds the money until your order reaches you.",
         None, ("Is my money safe?",)),
    Fact((("safe", "secure", "trust", "scam", "protected", "legit"),),
         "ODOS holds your payment. The shop is paid only after your order reaches you, and your code proves you have it. If something isn't right you can ask for a return within 14 days. "
         "Never pay a shop outside ODOS.",
         None, ("How do returns work?",)),
    Fact((("refund", "money"), ("long", "when", "back", "take")),
         "Once your return is approved, the refund goes to your ODOS wallet or back to the way you paid. To a bank or mobile money it usually takes a few business days.",
         ("My returns", f"{ACCOUNT}/Returns")),
    Fact((("return", "refund", "exchange", "damaged", "broken", "faulty"),),
         "You can ask for a return within 14 days of getting your order. Open **Returns** in your account, pick the item, say what is wrong and add photos. The shop or the ODOS team looks at it.",
         ("Start a return", f"{ACCOUNT}/Returns"), ("How long do refunds take?",)),
    Fact((("voucher", "coupon", "promo"), ("rejected", "working", "invalid", "fail", "failed")),
         "It may have run out, been used already, or need a bigger order. Open **Vouchers** in your account to see its terms.",
         ("My vouchers", f"{ACCOUNT}/Vouchers")),
    Fact((("voucher", "vouchers", "coupon", "promo"),),
         "Claim vouchers from Deals or from **Vouchers** in your account. At checkout, choose **Add a promo code** and pick one or type it in.",
         ("My vouchers", f"{ACCOUNT}/Vouchers"), ("What deals are on today?",)),
    Fact((("cancel", "move", "reschedule"), ("booking", "appointment", "service")),
         "Open the booking and choose **Cancel booking**. You see what you get back before you confirm. To change the time, choose **Ask to move it**.",
         ("My bookings", "/screens/services")),
    Fact((("booking", "bookings", "hire", "book a", "book an", "book the", "book my", "book some"),),
         "Open **Services**, choose one, then pick a day and time. Some are booked at once. For others the person accepts first or sends you a price. ODOS holds your payment until the work is done.",
         ("See services", "/screens/services")),
    Fact((("provider",), ("paid", "pay")),
         "You pay in the app and ODOS holds the money. It's released when you confirm the work, or 48 hours after the provider marks it complete.",
         ("See services", "/screens/services")),
    Fact((("offer", "negotiate", "bargain", "haggle", "reduce"), ("price", "offer", "can", "how", "make", "negotiate", "bargain")),
         "Where a shop takes offers, the product page has a button to suggest your price. The shop can accept, refuse or answer with another price in the chat.",
         ("My offers", "/screens/negotiations")),
    Fact((("chat", "message", "contact", "talk", "ask"), ("shop", "seller", "vendor")),
         "Open the product or the shop and choose **Chat**. Your conversations stay under Chats in your account.",
         ("My chats", f"{ACCOUNT}/Chats")),
    Fact((("address", "landmark", "location", "pin"), ("change", "add", "update", "save", "set", "how", "delete")),
         "Open **Addresses** in your account. A landmark is enough if your street has no name, and a pin on the map helps the rider most.",
         ("My addresses", f"{ACCOUNT}/Addresses")),
    Fact((("top", "add", "fund", "load"), ("wallet",)),
         "Open **Wallet** in your account and choose to top up with mobile money or card. You can then pay for an order from it.",
         ("My wallet", f"{ACCOUNT}/Wallet")),
    Fact((("delete", "close", "remove"), ("account",)),
         "Open **Account**, then **Delete account**. Finish or cancel any open orders and use your wallet balance first.",
         ("My account", "/(tabs)/profile")),
    Fact((("password", "email", "phone", "profile", "name"), ("change", "update", "edit", "forgot", "reset", "forgotten")),
         "Open **Account**, then your profile, to change your name, phone or photo. If you've forgotten your password, choose **Forgot password?** where you log in.",
         ("My account", "/(tabs)/profile")),
    Fact((("account", "guest", "register", "signup"), ("need", "without", "guest", "create", "make", "open", "register", "signup")),
         "You can look around without one. To buy, track orders, use vouchers and chat with shops, create a free account.",
         ("Create an account", "/(root)/(auth)/signin")),
    Fact((("sell on odos", "start selling", "become a seller", "become a vendor", "open a shop", "open my shop", "open my own shop",
           "register my shop", "i sell", "sell my", "how to sell", "be a seller"),),
         "You can sell products or offer a service from your phone. ODOS keeps 1% of a sale, and you withdraw your earnings to mobile money. Start from **Sell on ODOS** in your account.",
         ("My account", "/(tabs)/profile"), ("How do sellers get paid?",)),
    Fact((("seller", "sellers", "payout", "payouts", "withdraw", "withdrawal", "earnings", "commission"),),
         "Money from a sale is held until the order reaches the customer. Then it's in your earnings and you can withdraw it to mobile money. ODOS keeps 1% of a sale.",
         ("My earnings", "/vendor/wallet")),
    Fact((("add", "list", "upload", "post"), ("product", "products", "item", "listing"), ("how", "my", "a")),
         "In your shop, open **Products** and add one: a photo, a name, the price and how many you have. You can set sizes and colours too.",
         ("My products", "/vendor/products"), ("How do sellers get paid?",)),
    Fact((("market", "markets"),),
         "Markets on ODOS group shops by where they trade, such as Spintex or Kantamanto. Open **Markets** to walk through one.",
         ("See markets", "/screens/market")),
    Fact((("points", "loyalty", "rewards"),),
         "You earn points when you shop. Open **Rewards** to see what you have and what you can use it for.",
         ("My rewards", "/screens/loyalty")),
)


def look_up(text: str) -> Fact | None:
    """The fact that meets the most of what was asked. The earlier one wins a tie."""
    said = set(words_of(text)) | {singular(word) for word in words_of(text)}
    text = " ".join(words_of(text))
    best, score = None, 0
    for fact in FACTS:
        if all(any(word in said or has(text, word) for word in group) for group in fact.asks) and len(fact.asks) > score:
            best, score = fact, len(fact.asks)
    return best
