"""The Assistant's own answers: no outside AI, no cost, and only what ODOS really knows.

It reads what was asked, looks it up live, and answers with words and cards. It changes nothing: whatever moves
money, an order or a cart is a button the person presses.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import CartItem, Order, Product, ReturnRequest, Store, User
from app.schemas.assistant import AssistantActionRead, AssistantChatResponse, AssistantProductRead
from app.schemas.service import ServiceSummaryRead
from app.services import assistant_shopping as shopping
from app.services.assistant_context import AssistantUserSnapshot
from app.services.assistant_escalation import detect_escalation
from app.services.assistant_knowledge import look_up
from app.services.assistant_request import (
    SAME_WORK,
    SERVICE_WORDS,
    Wanted,
    combine,
    has,
    plain,
    plural,
    read,
    singular,
    words_of,
)
from app.services.assistant_shopping import money

ORDERS = "/screens/profileScreens/orders"
ACCOUNT = "/screens/profileScreens/Account"
SUPPORT = ("Chat with support", "/screens/support/chat")
SIGN_IN = ("Log in", "/(root)/(auth)/signin")

_ORDER_NUMBER = re.compile(r"\b(?:ord|odos)[-\s]?((?=[a-z]*\d)[a-z0-9]{4,12})\b", re.IGNORECASE)
_QUESTION = re.compile(r"^(?:how|what|what's|whats|can|could|do|does|is|are|why|when|where|will|who|which|should|i want to know|tell me)\b")
_ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4, "5th": 4, "last": -1}
_LIVE = {"pending_payment", "processing"}
_RETURNS = {
    "requested": "You've asked for a return. It hasn't been looked at yet.",
    "under_review": "Your return is being looked at now.",
    "awaiting_return": "Your return was accepted. Next, the item goes back to the shop.",
    "received": "Your return is back at the shop. The refund comes next.",
    "refunded": "Your return is finished and the refund has been paid.",
    "rejected": "Your return wasn't accepted. Open it to see why.",
}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclass
class Turn:
    """One question, and everything known around it."""

    db: Session
    user: User | None
    message: str
    text: str = ""
    #: What the person said before, oldest first.
    earlier: list[str] = field(default_factory=list)
    #: The shop or product it was opened from.
    about: dict[str, str] = field(default_factory=dict)
    snapshot: AssistantUserSnapshot | None = None
    shown: list[str] = field(default_factory=list)

    @property
    def store_id(self) -> str | None:
        return self.about.get("store_id") if self.about.get("type") == "store" else None


def _say(
    reply: str, *buttons: tuple | None, next: tuple[str, ...] | list[str] = (), **cards
) -> AssistantChatResponse:
    actions = [
        AssistantActionRead(label=item[0][:80], route=item[1], params=item[2] if len(item) > 2 else None)
        for item in buttons if item
    ]
    return AssistantChatResponse(
        reply=reply, suggested_actions=actions[:3], follow_ups=list(dict.fromkeys(next))[:4], **cards
    )


def _count(number: int, one: str, many: str | None = None) -> str:
    return f"{number} {one if number == 1 else many or one + 's'}"


def _sign_in(what: str) -> AssistantChatResponse:
    return _say(f"Log in and I can {what}.", SIGN_IN)


# ---------------------------------------------------------------- talking


def _greeting(turn: Turn) -> AssistantChatResponse | None:
    words = set(words_of(turn.text))
    if words & {"thanks", "thank", "thx", "medaase"} and len(words) < 7:
        return _say("You're welcome. Anything else?", next=("Show me today's deals", "Where is my order?") if turn.user else ("Show me today's deals",))
    if has(turn.text, "how are you", "how are you doing", "how is it going", "ete sen", "wo ho te sen"):
        return _say("I'm well, thank you. What can I find for you?", next=_openers(turn))
    if turn.text.strip(" .!") in {"ok", "okay", "yes", "yeah", "no", "cool", "nice", "great", "alright", "sure"}:
        return _say("Good. What next?", next=_openers(turn))
    if has(turn.text, "what is odos", "what's odos", "about odos", "who owns odos"):
        return _say(
            "ODOS brings shops and people who offer services across Ghana into one app. You buy from several shops in one cart, "
            "and ODOS holds your money until the order reaches you.", next=_openers(turn))
    hello = bool(words & {"hi", "hello", "hey", "morning", "afternoon", "evening", "chale", "akwaaba"}) and len(words) < 5
    can = has(turn.text, "what can you do", "how can you help", "what do you do", "who are you", "how do you work") or turn.text in {"help", "help me"}
    if not (hello or can):
        return None
    first = (turn.user.full_name or "").split(" ")[0] if turn.user else ""
    if can:
        reply = (
            "I can find products and services, compare them, and stay inside your budget. "
            "I can also tell you where your order is, what you can save, and how anything on ODOS works."
        )
    else:
        reply = f"Hello{f' {first}' if first else ''}. What are you looking for today?"
    return _say(reply, next=_openers(turn))


def _openers(turn: Turn) -> list[str]:
    if turn.snapshot and turn.snapshot.is_vendor:
        return ["What needs me today?", "How are my sales?", "Show me today's deals"]
    if turn.user:
        return ["Where is my order?", "Show me today's deals", "A gift under GH₵200"]
    return ["Show me today's deals", "A gift under GH₵200", "How does delivery work?"]


def _person(turn: Turn) -> AssistantChatResponse | None:
    if not (detect_escalation(turn.message) or has(turn.text, "support", "complain", "human", "real person")):
        return None
    asks_only = has(turn.text, "talk to", "speak to", "speak with", "human", "person", "agent", "support", "customer service") and len(words_of(turn.text)) < 10
    return _say(
        ("Of course. " if asks_only else "I'm sorry about that. ") + "The ODOS support team can look into it with you. Tell them what happened, and your order number if there is one.",
        SUPPORT, ("My orders", ORDERS) if turn.user else None,
    )


# ---------------------------------------------------------------- orders


def _day(when: date) -> str:
    left = (when - datetime.now(UTC).date()).days
    return "today" if left == 0 else "tomorrow" if left == 1 else f"{when:%A} {when.day} {when:%B}"


def _items(order: Order) -> str:
    if not order.items:
        return f"Order {order.order_number}"
    more = len(order.items) - 1
    return f"**{order.items[0].title}**" + (f" and {more} more" if more else "")


def _where(db: Session, order: Order, user: User) -> str:
    """Where an order is, in one or two sentences."""
    from app.services.delivery_views import attach_shopper_deliveries
    from app.services.order_state_service import payment_is_settled, vendor_stage

    what, state, collect = _items(order), (order.status or "").lower(), order.delivery_method == "collect"
    if state in {"delivered", "completed"}:
        on = f" on {order.delivered_at:%A} {order.delivered_at.day} {order.delivered_at:%B}" if order.delivered_at else ""
        return f"{what} was {'collected' if collect else 'delivered'}{on}."
    if state == "cancelled":
        back = {"successful": " Your refund has been paid.", "processing": " Your refund is on its way.", "pending": " Your refund is being arranged."}
        return f"{what} was cancelled.{back.get(order.refund_status or '', '')}"
    if state in {"expired", "payment_failed"} or (not payment_is_settled(order) and state != "pending_payment"):
        return f"{what} wasn't paid for, so it didn't go through."
    if state == "pending_payment":
        return f"{what} is waiting for your payment of {money(order.total_amount)}. The shop starts once it's paid."
    if order.cancellation_status == "requested":
        return f"You asked to cancel {what}. The shop has to agree, because they had already started on it."
    attach_shopper_deliveries(db, order, user)
    riders = [package.delivery for package in order.packages if getattr(package, "delivery", None)]
    moving = next((ride for ride in riders if ride.rider_first_name and ride.status not in {"delivered", "returned"}), None)
    if moving:
        eta = f" Expect it in about {_count(moving.eta_minutes, 'minute')}." if moving.eta_minutes else ""
        name, step = moving.rider_first_name, moving.step_label
        said = f"your rider, {name}, {step.removeprefix('Rider ')}" if step.startswith("Rider ") else f"{step}. Your rider is {name}"
        return f"{what}: {said}.{eta}"
    when = f" It's due {_day(order.deliver_on)}." if order.deliver_on and not collect and order.deliver_on >= datetime.now(UTC).date() else ""
    stage = vendor_stage(order)
    if stage == "ready":
        return f"{what} is packed and ready for you to collect." if collect else f"{what} is packed and waiting for a rider.{when}"
    said = {
        "pending": "is paid. We're waiting for the shop to accept it", "confirmed": "has been accepted by the shop. Packing comes next",
        "processing": "is being packed by the shop", "out_for_delivery": "is on its way to you",
    }.get(stage, "is being worked on")
    return f"{what} {said}.{when}"


def _orders(turn: Turn) -> AssistantChatResponse | None:
    number = _ORDER_NUMBER.search(turn.message)
    mentions = has(turn.text, "my order", "my orders", "latest order", "my recent order", "my parcel", "my package", "my delivery", "my items", "my rider", "the rider", "track", "my stuff", "my goods")
    asks = has(turn.text, "where", "when", "track", "status", "late", "cancel", "arrive", "arrived", "coming", "delayed", "reorder", "again", "last", "latest", "pay", "check")
    follows = bool(turn.earlier) and has(turn.text, "when will it arrive", "when is it coming", "when will it come", "when will it get here", "where is it now", "has it left", "can i cancel it", "cancel it", "how long will it take") and any(
        has(plain(said), "order", "parcel", "rider") for said in turn.earlier[-2:])
    if has(turn.text, "return", "refund", "exchange", "voucher", "address", "sell"):
        return None
    if not (number or follows or (mentions and (asks or len(words_of(turn.text)) < 5)) or has(turn.text, "orders", "order status", "last order", "order history", "order again", "reorder", "buy again", "buy it again")):
        return None
    if turn.user is None:
        return _sign_in("show you where your order is")
    query = select(Order).where(Order.user_id == turn.user.id, Order.hidden_at.is_(None))
    if number:
        order = turn.db.scalar(query.where(func.upper(Order.order_number).contains(number.group(1).upper(), autoescape=True)).limit(1))
        if order is None:
            return _say(f"I can't find order {number.group(0).upper()} in your account. Check the number in your orders.", ("My orders", ORDERS))
        found = [order]
    else:
        recent = list(turn.db.scalars(query.order_by(Order.placed_at.desc()).limit(20)))
        if not recent:
            return _say("You have no orders yet. When you place one, I can tell you where it is at any time.", next=["Show me today's deals", "How does delivery work?"])
        stages = ("out_for_delivery", "ready", "processing", "confirmed", "pending")
        live = sorted(
            (order for order in recent if (order.status or "").lower() in _LIVE),
            # The nearest to arriving first. What isn't paid for comes last.
            key=lambda order: (order.status == "pending_payment", stages.index(order.vendor_status) if order.vendor_status in stages else 9),
        )
        on_the_go = len(live)
        past = has(turn.text, "last order", "latest order", "order again", "reorder", "buy again", "buy it again", "order history", "past orders", "old orders")
        found = recent[:1] if past and not has(turn.text, "history", "past", "old") else recent[:3] if past else live[:3] or recent[:1]
    first = found[0]
    open_it = ("Open order", f"{ORDERS}/[orderId]", {"orderId": str(first.id)})
    ids = [str(order.id) for order in found]
    if "cancel" in turn.text:
        from app.services.order_state_service import can_request_cancellation

        allowed = can_request_cancellation(first)
        if allowed:
            reply = f"Yes, you can still cancel {_items(first)}." + (
                " The shop has started on it, so they have to agree first." if allowed.requires_review else ""
            ) + " Open the order and choose **Cancel order**."
        else:
            reply = allowed.reason or "That order can't be cancelled now."
        return _say(reply, open_it, None if allowed else SUPPORT, order_ids=ids[:1])
    if has(turn.text, "order again", "reorder", "buy again", "buy it again"):
        return _say(f"Your last order was {_items(first)}. Open it and choose **Buy again**.", open_it, order_ids=ids[:1])
    if len(found) > 1:
        if first.status not in _LIVE:
            return _say("Here are your latest orders.", ("All my orders", ORDERS), order_ids=ids)
        many = f"You have {_count(on_the_go, 'order')} on the go." + (" These are the nearest." if on_the_go > len(found) else "")
        return _say(f"{many} {_where(turn.db, first, turn.user)}", ("All my orders", ORDERS), order_ids=ids, next=("How does the delivery code work?", "How do returns work?"))
    over = (first.status or "").lower() not in _LIVE
    return _say(
        ("You have nothing on the way. " if over and not number else "") + _where(turn.db, first, turn.user),
        open_it, ("All my orders", ORDERS), order_ids=ids,
        next=["How do returns work?", "Buy it again"] if over else ["Can I cancel it?", "How does the delivery code work?"],
    )


# ---------------------------------------------------------------- the person's own things


def _mine(turn: Turn) -> AssistantChatResponse | None:
    text = turn.text
    if has(text, "wallet", "my balance", "how much do i have") and has(text, "balance", "much", "wallet balance", "my wallet", "check") and not has(text, "top up", "add money", "pay", "how do"):
        if turn.user is None:
            return _sign_in("show your wallet balance")
        from app.controllers.customer_wallet_controller import fetch_customer_wallet

        wallet = fetch_customer_wallet(turn.db, turn.user)
        tail = "It can pay for an order that it covers." if wallet.available_balance else "Top it up with mobile money or card to pay from it."
        return _say(f"You have **{money(wallet.available_balance)}** in your ODOS wallet. {tail}", ("My wallet", f"{ACCOUNT}/Wallet"))
    if has(text, "my voucher", "my vouchers", "my coupons", "any voucher", "any vouchers", "have a voucher", "have vouchers", "vouchers do i have", "voucher do i have", "available vouchers") and not has(text, "how", "apply", "why"):
        if turn.user is None:
            return _sign_in("show your vouchers")
        from app.controllers.voucher_controller import list_user_vouchers

        ready = [item for item in list_user_vouchers(turn.db, turn.user) if str(getattr(item.status, "value", item.status)) in {"active", "available"}]
        if not ready:
            return _say("You have no vouchers to use right now. Shops add new ones in Deals.", ("See deals", "/screens/deals"))
        lines = [
            f"- **{item.code}**: {item.reward_text.replace('GHS ', 'GH₵')}" + (f", on {money(item.min_subtotal)} or more" if item.min_subtotal else "")
            + (f", only at {item.store_name}" if item.store_name else "") for item in ready[:4]
        ]
        return _say(f"You have {_count(len(ready), 'voucher')} to use:\n" + "\n".join(lines), ("My vouchers", f"{ACCOUNT}/Vouchers"), next=("How do I use a voucher?",))
    if has(text, "my return", "my returns", "my refund", "refund status", "return status", "status of my return") and not has(text, "how", "start"):
        if turn.user is None:
            return _sign_in("check your return")
        last = turn.db.scalar(select(ReturnRequest).where(ReturnRequest.user_id == turn.user.id).order_by(ReturnRequest.created_at.desc()).limit(1))
        if last is None:
            return _say("You have no returns. You can ask for one within 14 days of getting an order.", ("Start a return", f"{ACCOUNT}/Returns"))
        amount = f" The refund is {money(last.refund_amount)}." if last.refund_amount and last.status != "rejected" else ""
        return _say(_RETURNS.get(last.status, f"Your latest return is {last.status.replace('_', ' ')}.") + amount, ("My returns", f"{ACCOUNT}/Returns"), SUPPORT)
    if has(text, "my cart", "the cart", "in cart", "check out", "checkout", "my basket") and not has(text, "how", "voucher", "promo", "card"):
        if turn.user is None:
            return _say("Your cart is one tap away. You log in when you pay.", ("Go to cart", "/(root)/(tabs)/cart"))
        rows = list(turn.db.scalars(select(CartItem).where(CartItem.user_id == turn.user.id)))
        if not rows:
            return _say("Your cart is empty.", next=("Show me today's deals", "What's new?"))
        pieces = sum(row.quantity for row in rows)
        prices = {item.id: item for item in shopping.visible(turn.db, [row.product_id for row in rows])}
        known = [row for row in rows if row.product_id in prices]
        total = f" They come to about **{money(sum(prices[row.product_id].price * row.quantity for row in known))}** before delivery." if len(known) == len(rows) else ""
        gone = len(rows) - len(known)
        return _say(
            f"You have {_count(pieces, 'item')} in your cart.{total}" + (f" {_count(gone, 'of them is', 'of them are')} no longer on sale." if gone else ""),
            ("Go to cart", "/(root)/(tabs)/cart"), ("Check out", "/(root)/screens/Checkout"), next=("Do I have any vouchers?", "How much is delivery?"),
        )
    return None


def _selling(turn: Turn) -> AssistantChatResponse | None:
    if not (turn.snapshot and turn.snapshot.is_vendor and turn.user):
        return None
    text = turn.text
    wants = {
        "needs": has(text, "needs me", "need me", "need my attention", "to do", "my shop", "my business", "how is business"),
        "sales": has(text, "my sales", "sales today", "sold today", "how much did i sell", "how much have i sold", "am i doing", "made today", "sales"),
        "stock": has(text, "low stock", "running low", "my stock", "run out", "out of stock", "restock", "my inventory"),
        "money": has(text, "payout", "withdraw", "my earnings", "earnings", "can i withdraw", "my commission"),
        "orders": has(text, "new orders", "orders to accept", "shop orders", "customer orders", "pending orders", "orders waiting", "new orders waiting"),
    }
    if not any(wants.values()) or has(text, "how do sellers", "on sale", "flash sale"):
        return None
    from fastapi import HTTPException

    from app.controllers.vendor_controller import fetch_vendor_dashboard

    try:
        shop = fetch_vendor_dashboard(turn.db, turn.user)
    except HTTPException:
        return None
    if wants["money"]:
        held = f" {money(shop.pending_withdrawal_balance)} is already on its way out." if shop.pending_withdrawal_balance else ""
        return _say(f"You can withdraw **{money(shop.available_balance)}** now.{held} ODOS keeps 1% of a sale.", ("My earnings", "/vendor/wallet"), next=("How are my sales?",))
    if wants["stock"]:
        low = list(turn.db.execute(
            select(Product.title, Product.stock).where(Product.vendor_user_id == turn.user.id, Product.is_active.is_(True), Product.stock <= 5)
            .order_by(Product.stock, Product.title).limit(5)).all())
        if not low:
            return _say("Nothing is running low. Every product you sell has more than 5 left.", ("My products", "/vendor/products"))
        lines = "\n".join(f"- {title}: {'sold out' if left <= 0 else f'{left} left'}" for title, left in low)
        return _say(f"These need restocking:\n{lines}", ("My products", "/vendor/products"), next=("How are my sales?",))
    if wants["sales"] and not wants["needs"]:
        today = f"You've sold **{money(shop.today_sales)}** today from {_count(shop.today_orders, 'order')}." if shop.today_orders else "No sales yet today."
        return _say(f"{today} In all, {shop.store_name} has sold {money(shop.total_sales)}.", ("My dashboard", "/vendor/dashboard"), ("My earnings", "/vendor/wallet"), next=("What needs me today?", "What is running low?"))
    todo = [
        text for count, text in (
            (shop.pending_orders, f"{_count(shop.pending_orders, 'order')} to accept"),
            (shop.processing_orders, f"{_count(shop.processing_orders, 'order')} to pack"),
            (shop.out_of_stock_count, f"{_count(shop.out_of_stock_count, 'product')} sold out"),
            (shop.low_stock_count, f"{_count(shop.low_stock_count, 'product')} running low"),
        ) if count
    ]
    if not todo:
        return _say(f"Nothing is waiting for you at {shop.store_name}.", ("My dashboard", "/vendor/dashboard"), next=("How are my sales?",))
    return _say(
        f"At {shop.store_name} you have:\n" + "\n".join(f"- {item}" for item in todo),
        ("Shop orders", "/vendor/orders") if shop.pending_orders or shop.processing_orders else ("My products", "/vendor/products"),
        next=("How are my sales?", "What is running low?", "How much can I withdraw?"),
    )


# ---------------------------------------------------------------- one product


def _pointed_at(turn: Turn) -> str | None:
    """The product that "it", "this" or "the second one" means."""
    for word, at in _ORDINALS.items():
        if has(turn.text, f"{word} one", f"the {word}", f"{word} product") and turn.shown:
            return turn.shown[at] if -len(turn.shown) <= at < len(turn.shown) else None
    if turn.about.get("type") == "product":
        return turn.about.get("product_id")
    if has(turn.text, "it", "this", "that", "this one", "that one") and len(turn.shown) == 1:
        return turn.shown[0]
    return None


def _one_product(turn: Turn) -> AssistantChatResponse | None:
    product_id = _pointed_at(turn)
    if not product_id:
        return None
    text = turn.text
    if has(text, "under", "find", "search", "looking for") and read(text).words:
        return None
    product = turn.db.scalar(select(Product).where(Product.id == product_id))
    card = next(iter(shopping.visible(turn.db, [product_id])), None)
    if product is None or card is None:
        return _say("That one is no longer on sale.", next=("Show me something similar",) if product else ())
    store = turn.db.get(Store, card.store_id) if card.store_id else None
    chat = ("Chat with the shop", "/screens/productDetails/chat/[vendorId]", {"vendorId": card.store_id, "vendorName": card.store_name or ""}) if card.store_id else None
    # Opened from this product, its card would say nothing new.
    only = {} if turn.about.get("type") == "product" else {"products": [card]}
    asks_next = ["Is it in stock?", "Show me something similar", "Can I return it?"]

    if has(text, "similar", "like this", "like it", "alternatives", "alternative", "others like", "something else", "compare"):
        others = shopping.like(turn.db, product)
        if has(text, "compare") and others:
            table, words = shopping.compare([card, *others[:2]])
            return _say(words, comparison=table, products=[card, *others[:2]], next=("Which is cheapest?",))
        return _say(f"Here are some like **{card.title}**." if others else f"I found nothing else like **{card.title}**.", products=others, next=("Compare the first two",) if len(others) > 1 else ())
    if has(text, "cheaper", "too expensive", "less expensive"):
        less = [item for item in shopping.like(turn.db, product, limit=40) if item.price < card.price][: shopping.PAGE]
        return _say(f"{'This is' if len(less) == 1 else 'These are'} like it, for less than {money(card.price)}." if less else f"That's the lowest price I can find for something like it, {money(card.price)}.", products=less, next=("Compare the first two",) if len(less) > 1 else ())
    if has(text, "sizes", "size") and has(text, "colours", "colors"):
        both = [f"{name}: {', '.join(options)}." for name, options in (("Sizes", card.size_options), ("Colours", card.color_options)) if options]
        return _say(" ".join(both) or "The shop lists one size and one colour. Ask them if there are others.", chat, next=asks_next, **only)
    if has(text, "size", "sizes", "fit") or read(text).size:
        size, options = read(text).size, card.size_options or []
        if not options:
            return _say("It comes in one size, or the shop hasn't listed any. Ask them to be sure.", chat, next=asks_next, **only)
        if size:
            there = any(size in {option.lower(), *words_of(option)} for option in options)
            return _say(f"{'Yes, it comes' if there else 'No, it does not come'} in size {size.upper()}. Sizes: {', '.join(options)}.", chat, next=asks_next, **only)
        return _say(f"It comes in {', '.join(options)}.", chat, next=asks_next, **only)
    if has(text, "colour", "colours", "color", "colors") or read(text).colour:
        colour, options = read(text).colour, card.color_options or []
        if not options:
            return _say("The shop lists one colour, the one in the photo. Ask them if there are others.", chat, next=asks_next, **only)
        if colour:
            there = any(name in words_of(option) for option in options for name in colour.split(" and "))
            return _say(f"{'Yes' if there else 'No'}. It comes in {', '.join(options)}.", chat, next=asks_next, **only)
        return _say(f"It comes in {', '.join(options)}.", chat, next=asks_next, **only)
    if has(text, "stock", "available", "left", "sold out"):
        left = card.stock or 0
        return _say(f"Yes, {'only ' + str(left) + ' left' if left <= 5 else 'it is in stock'}.", chat, next=["How soon can I get it?", "Can I return it?"], **only)
    if has(text, "return", "returnable", "refund"):
        if product.is_returnable:
            return _say("You can return this one. Ask within 14 days of getting it, and the shop or ODOS looks at it.", next=["Is it in stock?", "How long do refunds take?"], **only)
        return _say("No, the shop marks this one as not returnable. If it comes damaged or isn't what you ordered, tell support.", SUPPORT, next=["Is it in stock?"], **only)
    if has(text, "negotiate", "bargain", "offer", "reduce", "last price", "discount", "deal", "deals", "on sale"):
        if card.old_price and card.old_price > card.price:
            return _say(f"Yes, it's down to **{money(card.price)}** from {money(card.old_price)}." + (" The shop takes offers too." if product.is_negotiable else ""), next=asks_next, products=[card])
        if product.is_negotiable:
            return _say("Yes, this shop takes offers on it. Open it and suggest your price.", next=asks_next, **only)
        return _say(f"The price is fixed at {money(card.price)}.", next=["Show me something cheaper"], **only)
    if has(text, "deliver", "delivery", "arrive", "how soon", "get it", "pick up", "collect"):
        place = f" {store.title} is in {store.city}." if store and store.city else ""
        return _say(f"The day and the exact fee show at checkout, before you pay. They depend on how far you are from the shop.{place}", next=["What delivery options are there?", "Is it in stock?"], **only)
    if has(text, "who sells", "which shop", "what shop", "seller", "the shop") and store:
        where = f", in {store.city}" if store.city else ""
        return _say(f"**{store.title}** sells it{where}." + (f" The shop is rated {store.rating:.1f}." if store.rating else ""), ("Open shop", "/screens/stores/[id]", {"id": store.id, "title": store.title}), chat, next=asks_next)
    if has(text, "price", "cost", "how much"):
        saved = f", down from {money(card.old_price)}" if card.old_price and card.old_price > card.price else ""
        return _say(f"It costs **{money(card.price)}**{saved}.", next=asks_next, **only)
    if has(text, "rating", "reviews", "review", "any good", "good quality", "worth"):
        rated = f"It's rated **{card.rating:.1f}** out of 5" + (f" by {_count(int(card.reviews), 'buyer')}." if (card.reviews or "").isdigit() and card.reviews != "0" else ".") if card.rating else "Nobody has reviewed it yet."
        return _say(rated, chat, next=asks_next, **only)
    if has(text, "cart", "buy", "take it", "want it", "add", "order it"):
        return _say("Here it is. Tap the plus to add it to your cart.", next=["Show me something similar", "How much is delivery?"], products=[card])
    if has(text, "about", "tell me", "details", "describe", "material", "made of", "what is", "more"):
        told = (product.description or "").strip()
        told = told if len(told) <= 320 else told[:320].rsplit(" ", 1)[0] + "…"
        return _say(told or "The shop hasn't said much about it. Ask them anything you want to know.", chat, next=asks_next, **only)
    if turn.about.get("type") == "product" and len(turn.shown) < 2 and has(text, "this", "it"):
        return _say(f"Ask the shop about that. They know **{card.title}** best.", chat, next=asks_next)
    return None


def _this_shop(turn: Turn) -> AssistantChatResponse | None:
    """About the shop it was opened from: where, when, and what it has."""
    store = turn.db.get(Store, turn.store_id) if turn.store_id else None
    if store is None:
        return None
    text = turn.text
    for word in words_of(store.title):
        text = re.sub(rf"\b{re.escape(word)}\b", " ", text)
    chat = ("Chat with the shop", "/screens/productDetails/chat/[vendorId]", {"vendorId": store.id, "vendorName": store.title})
    if has(text, "open", "close", "closed", "hours", "opening"):
        today = (store.business_hours or {}).get(_DAYS[datetime.now(UTC).weekday()])
        if store.is_on_vacation:
            return _say(f"{store.title} is taking a break." + (f" {store.vacation_message}" if store.vacation_message else ""), chat)
        if not isinstance(today, dict) or not (today.get("closed") or today.get("open") and today.get("close")):
            return _say("The shop hasn't given its hours. You can order at any time, and they'll see it when they open.", chat)
        # Ghana keeps UTC all year.
        now = f"{datetime.now(UTC):%H:%M}"
        if today.get("closed"):
            return _say(f"{store.title} is closed today. You can still order, and they'll see it when they open.", chat)
        is_open = today["open"] <= now < today["close"]
        return _say(f"{store.title} is {'open now' if is_open else 'closed now'}. Today's hours are {today['open']} to {today['close']}." + ("" if is_open else " You can still order."), chat)
    if has(text, "where", "located", "location", "address", "far") and not has(text, "order"):
        place = ", ".join(part for part in (store.address, store.city) if part)
        return _say(f"{store.title} is at {place}." if place else "The shop hasn't put its address up. Ask them.", chat, ("Open shop", "/screens/stores/[id]", {"id": store.id, "title": store.title}))
    if has(text, "rating", "reviews", "trust", "trusted", "verified", "any good"):
        rated = f"{store.title} is rated **{store.rating:.1f}** out of 5." if store.rating else f"Nobody has rated {store.title} yet."
        checked = " ODOS has checked the business behind it." if store.verification_status == "verified" else ""
        return _say(f"{rated}{checked} ODOS holds your money until your order reaches you.", chat)
    asks_all = has(text, "what do you sell", "what do they sell", "what does", "sell here", "suggest", "recommend", "browse", "what do you have", "what should i", "show me everything", "popular", "best")
    wanted = read(text)
    if asks_all and not (wanted.words or wanted.narrowed and wanted.sort != "popular"):
        found = shopping.find(turn.db, Wanted(), store_id=store.id)
        return _say(f"{store.title} has {_count(found.total, 'product')}. Start with these.", products=found.products, next=("What's on sale?", "Are you open now?", "Cheapest first")) if found.products else _say(f"{store.title} has nothing on sale right now.", chat)
    if wanted.on_sale and not wanted.words:
        found = shopping.find(turn.db, Wanted(on_sale=True), store_id=store.id)
        if found.gave_up or not found.products:
            return _say(f"{store.title} has nothing reduced right now.", chat, next=("What do you sell?",))
        return _say(f"{_count(found.total, 'thing is', 'things are')} reduced at {store.title}.", products=found.products)
    return None


def _compare(turn: Turn) -> AssistantChatResponse | None:
    if not has(turn.text, "compare", "difference", "versus", "vs", "which is better", "which one is better", "which is cheapest", "which is cheaper", "which should i buy", "which one should i"):
        return None
    named: list[AssistantProductRead] = []
    sides = re.split(r"\b(?:versus|vs|and|with|or)\b", re.sub(r"\b(?:compare|difference|between|which is better|the)\b", " ", turn.text))
    if len(sides) > 1:
        for side in sides[:3]:
            # A black and gold mirror answers to both names, so each side takes one of its own.
            taken = {item.id for item in named}
            found = shopping.product_named(turn.db, side, store_id=turn.store_id, besides=taken) if read(side).words else None
            if found:
                named.append(found)
    if len(named) < 2:
        picked = [turn.shown[at] for word, at in _ORDINALS.items() if has(turn.text, word) and -len(turn.shown) <= at < len(turn.shown)]
        ids = picked if len(set(picked)) > 1 else turn.shown[: 2 if has(turn.text, "two") else 3]
        if turn.about.get("product_id") and not turn.shown:
            return None
        named = shopping.visible(turn.db, ids)
    if len(named) < 2:
        return _say("Tell me the two you want side by side, such as “compare the black mirror and the gold mirror”.")
    table, words = shopping.compare(named)
    return _say(words, comparison=table, products=named[:3])


# ---------------------------------------------------------------- finding


def _services(turn: Turn) -> AssistantChatResponse | None:
    words = {singular(word) for word in words_of(turn.text)}
    asked = [word for word in SERVICE_WORDS if (singular(word) in words if " " not in word else has(turn.text, word))]
    booking = bool(re.search(r"(?:^|\b(?:i|to|can i|me|please)\s+)book (?:a|an|the|some|my)\b", turn.text))
    person = has(turn.text, "someone to", "somebody to", "someone who", "who can fix", "who can repair", "come to my house", "come and fix")
    if not (asked or booking or person) or has(turn.text, "customer service"):
        return None
    general = {"service", "services", "repair", "repairs"}
    wanted = read(turn.text)
    terms = [word for word in wanted.words if word not in {"service", "book", "booking", "hire", "provider"}]
    if not terms and (booking or has(turn.text, "how", "booking", "bookings", "cancel", "paid")):
        return None
    from app.controllers.service_controller import search_services

    def look(query: str | None) -> list:
        return search_services(turn.db, query=query, store_id=turn.store_id, min_price=wanted.low, max_price=wanted.high, sort=None, limit=shopping.PAGE)

    hits, seen = [], set()
    for term in terms or [None]:
        for way in [None] if term is None else sorted({term}.union(*(work for work in SAME_WORK if term in work)), key=lambda way: (way != term, way)):
            for item in look(way):
                if item.id not in seen:
                    seen.add(item.id)
                    hits.append(item)
    see = ("All services", "/screens/services")
    if not hits:
        if not (booking or person or set(asked) - general):
            return None
        others = look(None)
        return _say("Nobody on ODOS offers that yet." + (" Here is what people offer now." if others else ""), see, services=_service_cards(others))
    what = "one" if len(hits) == 1 else "these"
    return _say(f"I found {what}. Open {'it' if what == 'one' else 'one'} to see the days and times. ODOS holds your payment until the work is done.", see, services=_service_cards(hits[: shopping.PAGE]), next=("How do I book a service?", "Can I cancel a booking?"))


def _service_cards(items: list) -> list[ServiceSummaryRead]:
    return [ServiceSummaryRead.model_validate(item, from_attributes=True) for item in items]


def _shops(turn: Turn) -> AssistantChatResponse | None:
    text = turn.text
    if has(text, "how many shops", "how many stores", "number of shops", "how many sellers"):
        count = turn.db.scalar(select(func.count()).select_from(Store).where(Store.is_active.is_(True), Store.status == "active", Store.is_on_vacation.is_(False))) or 0
        return _say(f"{_count(count, 'shop is', 'shops are')} open on ODOS now.", ("See markets", "/screens/market"))
    if turn.store_id or has(text, "deliver", "delivery") or not has(text, "shops", "stores", "sellers", "which shop", "a shop", "shop that", "shop in", "who sells", "boutique", "boutiques", "markets"):
        return None
    words = tuple(word for word in read(text).words if word not in {"seller", "market"})
    found = shopping.shops(turn.db, words)
    sells = False
    if words:
        # Those that sell it count too, whatever they call themselves.
        sold = shopping.find(turn.db, Wanted(words=words))
        ids = {item.store_id for item in sold.products} - {shop.id for shop in found} if not sold.gave_up else set()
        sells = not found
        found = [*found, *(shop for shop in shopping.shops(turn.db, (), limit=300) if shop.id in ids)][: shopping.PAGE]
    if not found:
        return _say("I can't find a shop like that yet. Try a market instead.", ("See markets", "/screens/market"))
    one = len(found) == 1
    if sells:
        reply = f"{'This shop sells' if one else 'These shops sell'} {' '.join([*words[:-1], plural(words[-1])])}."
    else:
        reply = "I found this shop." if one else f"I found {len(found)} shops." if words else "These shops are open on ODOS."
    return _say(reply, ("See markets", "/screens/market"), stores=found)


def _described(wanted: Wanted) -> str:
    """The request said back: "black dresses under GH₵200"."""
    words = [*wanted.words[:-1], *map(plural, wanted.words[-1:])]
    thing = " ".join([*([wanted.colour] if wanted.colour else []), *(words or (["products"] if wanted.colour else []))]) or ("gifts" if wanted.gift else "products")
    if wanted.size:
        thing += f" in size {wanted.size.upper()}"
    if wanted.low and wanted.high:
        return f"{thing} between {money(wanted.low)} and {money(wanted.high)}"
    return thing + (f" under {money(wanted.high)}" if wanted.high else f" over {money(wanted.low)}" if wanted.low else "")


def _was_shopping(said: str) -> bool:
    """Whether an earlier message was about finding something, so "cheaper" can build on it."""
    return look_up(said) is None and not has(plain(said), "order", "orders", "cart", "wallet", "voucher", "vouchers", "sales", "withdraw", "return", "compare", "account")


def _products(turn: Turn) -> AssistantChatResponse | None:
    if has(turn.text, "what do you sell", "what do you have", "what can i buy", "what is on odos"):
        found = shopping.find(turn.db, Wanted(sort="popular"))
        return _say("Fashion, beauty, things for the home and more, from shops across Ghana. These are popular now.", ("Search", "/screens/search"), products=found.products, next=("Show me today's deals", "What's new?"))
    wanted = combine([said for said in turn.earlier if _was_shopping(said)], turn.message, shopping.PAGE)
    if not (wanted.words or wanted.narrowed or wanted.gift):
        return None
    found = shopping.find(turn.db, wanted, store_id=turn.store_id)
    elsewhere = False
    if turn.store_id and (not found.products or "words" in found.gave_up):
        wider = shopping.find(turn.db, wanted)
        if wider.products and "words" not in wider.gave_up:
            found, elsewhere = wider, True
    what, shown = _described(found.wanted), found.products
    shop_name = turn.about.get("store_name") or "this shop"
    if not shown:
        if found.total:
            return _say("That's all of them.", next=("Show me today's deals", "What's new?"))
        if wanted.words or wanted.colour:
            typed = " ".join(part for part in (wanted.colour, wanted.typed) if part)
            return _say(f"I can't find “{typed}” on ODOS right now. New things come in every day, so try another word.", ("Search", "/screens/search"), next=("What's new?", "Show me today's deals"))
        return None
    lead = {
        "colour": f"I found none in {wanted.colour}, but these come close.",
        "size": f"None list size {(wanted.size or '').upper()}, but these may suit. Ask the shop about the size.",
        "price": f"Nothing at that price. The cheapest start at {money(shown[0].price)}.",
        "words": "I couldn't match all of that, but these come close.",
        "sale": "None of these are reduced right now.",
        "cheaper": f"That's as low as it goes, {money(shown[0].price)}.",
    }.get(found.gave_up[0] if found.gave_up else "")
    if len(found.gave_up) > 1:
        lead = "Nothing fits exactly. These are the closest."
    if wanted.skip:
        lead = "Here are some more."
    if lead is None:
        if wanted.cheaper and not found.gave_up:
            lead = f"These cost less, from {money(shown[0].price)}."
        elif wanted.sort == "rated" and not any(item.rating for item in shown):
            lead = f"Nobody has reviewed these {what} yet, so I can't say which is best."
        elif len(shown) == 1:
            lead = f"I found one: **{shown[0].title}**, {money(shown[0].price)}."
        else:
            total = f"{found.total} " if found.total <= 99 else "many "
            order = {"cheap": ", cheapest first", "rated": ", best rated first", "new": ", newest first", "dear": ", dearest first", "popular": ", most popular first"}.get(wanted.sort or "", "")
            kind = f"reduced {what}" if wanted.on_sale else what
            lead = f"I found {total}{kind}{order}. They go from {money(min(item.price for item in shown))} to {money(max(item.price for item in shown))}." if wanted.words else f"Here are {kind}{order}."
    if elsewhere:
        lead = f"{shop_name} doesn't have that, but other shops do."
    if found.read_as:
        lead = f"Showing **{' '.join(found.read_as.values())}**. {lead}"
    chips = []
    if found.total > wanted.skip + len(shown):
        chips.append("Show more")
    if len(shown) > 1:
        chips.append("Compare the first two")
        if not {"cheaper", "price"} & set(found.gave_up) and wanted.sort != "cheap":
            chips.append("Show me cheaper ones")
    if wanted.words and not wanted.colour and (colours := _colours_of(shown)):
        chips.append(f"In {colours}")
    if wanted.sort != "rated" and any(item.rating for item in shown):
        chips.append("Best rated")
    return _say(lead, products=shown, next=chips)


def _colours_of(items: list[AssistantProductRead]) -> str | None:
    """A colour at least two of them come in."""
    from app.services.assistant_request import COLOURS

    seen: dict[str, int] = {}
    for item in items:
        for colour in {word for option in item.color_options or [] for word in words_of(option)} & COLOURS:
            seen[colour] = seen.get(colour, 0) + 1
    best = max(seen, key=lambda name: (seen[name], name), default=None)
    return best if best and 1 < seen[best] < len(items) else None


def _how(turn: Turn, *, sure: bool) -> AssistantChatResponse | None:
    """How ODOS works. `sure` is when it's plainly a question and not a thing to buy."""
    fact = look_up(turn.message)
    if fact is None:
        return None
    asked = {word for group in fact.asks for word in group}
    plainly = _QUESTION.match(turn.text) or len(fact.asks) > 1 or set(read(turn.text).words) <= asked
    if sure and not plainly:
        return None
    return _say(fact.answer, fact.button, next=fact.next)


def _unsure(turn: Turn) -> AssistantChatResponse:
    return _say("I didn't catch that. Tell me what you want to buy, or ask about an order, delivery, payment or a return.", SUPPORT, next=_openers(turn))


#: Asked in this order. The first that has something to say answers.
STEPS: tuple[Callable[[Turn], AssistantChatResponse | None], ...] = (
    _greeting, _person, _selling, _orders, _mine, _compare, _one_product, _this_shop, _services, _shops,
    lambda turn: _how(turn, sure=True), _products, lambda turn: _how(turn, sure=False),
)


def answer(
    db: Session,
    user: User | None,
    message: str,
    *,
    earlier: list[str] | None = None,
    about: dict[str, str] | None = None,
    snapshot: AssistantUserSnapshot | None = None,
    shown: list[str] | None = None,
) -> AssistantChatResponse:
    turn = Turn(db, user, message, plain(message), list(earlier or []), dict(about or {}), snapshot, list(shown or []))
    for step in STEPS:
        if found := step(turn):
            return found
    return _unsure(turn)
