"""What the Assistant answers by itself must be true, useful, and name only what the app has."""

import uuid
from datetime import UTC, datetime

import pytest

from app.models import AssistantConversation, AssistantMessage, Product, Store
from app.schemas.assistant import AssistantChatRequest
from app.services.assistant_brain import answer
from app.services.assistant_context import AssistantUserSnapshot, build_assistant_user_context
from app.services.assistant_memory import history_from_conversation, last_shown_products, load_conversation_messages
from app.services.assistant_request import combine, plural, read
from app.services.assistant_service import chat_with_assistant
from app.services.assistant_tools import execute_assistant_tool


@pytest.fixture
def shop(db):
    """One open shop with a few things in it. Titles are made-up words, so nothing else can match."""
    store = Store(id=f"s-{uuid.uuid4().hex[:8]}", slug=uuid.uuid4().hex, title="Zuma Corner", image_key="", status="active", is_active=True, city="Osu")
    db.add(store)
    db.flush()

    def stock(title, price, **more):
        product = Product(id=f"p-{uuid.uuid4().hex[:8]}", title=title, image_key="", price=price, store_id=store.id, **{"stock": 9, "status": "active", "is_active": True, **more})
        db.add(product)
        db.flush()
        return product

    store.stock = stock
    return store


def ask(db, message, user=None, **more):
    return answer(db, user, message, **more)


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("Find me a red dress under GH₵200", {"words": ("dress",), "colour": "red", "high": 200}),
        ("sofa between 2k and 9,000", {"words": ("sofa",), "low": 2000, "high": 9000}),
        ("sneakers size 42", {"words": ("sneaker",), "size": "42", "high": None}),
        ("I have 500 cedis", {"words": (), "high": 500}),
        ("gift for my mum under 300", {"words": (), "gift": True, "high": 300}),
        ("any black t-shirts on sale", {"words": ("tshirt",), "colour": "black", "on_sale": True}),
        ("what sizes do you have", {"size": None}),
        ("today's deals", {"words": (), "on_sale": True}),
    ],
)
def test_a_request_is_read_for_what_it_asks(said, expected):
    wanted = read(said)
    assert {key: getattr(wanted, key) for key in expected} == expected


def test_a_follow_up_narrows_what_was_asked_and_a_new_thing_starts_over():
    wanted = combine(["red dress", "under 500"], "in black", 6)
    assert (wanted.words, wanted.colour, wanted.high) == (("dress",), "black", 500)
    assert combine(["red dress", "under 500"], "a lamp", 6).high is None
    assert combine(["red dress"], "show more", 6).skip == 6
    assert combine(["sofa", "cheaper"], "best rated", 6).cheaper == 0


@pytest.mark.parametrize(("one", "many"), [("dress", "dresses"), ("sofa", "sofas"), ("body", "bodies"), ("shoes", "shoes"), ("watch", "watches")])
def test_more_than_one(one, many):
    assert plural(one) == many


def test_it_finds_within_the_price_and_the_colour(db, shop):
    shop.stock("Zorblat Lamp", 90, color_options=["Black"])
    dear = shop.stock("Zorblat Lamp Grand", 400, color_options=["Gold"])
    cheap = ask(db, "zorblat under 100")
    assert [item.title for item in cheap.products] == ["Zorblat Lamp"]
    assert cheap.products[0].store_name == "Zuma Corner"
    assert [item.id for item in ask(db, "gold zorblat").products] == [dear.id]
    assert ask(db, "in gold", earlier=["zorblat"]).products[0].id == dear.id
    assert ask(db, "cheaper ones", earlier=["gold zorblat"]).reply.startswith("That's as low as it goes")


def test_it_says_when_it_had_to_let_something_go(db, shop):
    shop.stock("Zorblat Lamp", 90, color_options=["Black"])
    assert "none in pink" in ask(db, "pink zorblat").reply
    assert "cheapest start at GH₵90" in ask(db, "zorblat under 20").reply
    nothing = ask(db, "quxwibble")
    assert not nothing.products and "can't find" in nothing.reply


def test_a_misspelt_word_finds_the_right_thing_but_not_a_different_one(db, shop):
    shop.stock("Zorblatting Lamp", 90)
    assert ask(db, "zorblating").products
    assert not ask(db, "yorblatting").products


def test_what_cannot_be_bought_is_never_shown(db, shop):
    shop.stock("Zorblat Sold", 10, stock=0)
    shop.stock("Zorblat Draft", 10, status="draft", is_active=False)
    assert not ask(db, "zorblat").products
    shop.stock("Zorblat Away", 10)
    shop.is_on_vacation = True
    db.flush()
    assert not ask(db, "zorblat").products


def test_two_are_set_side_by_side(db, shop):
    small, big = shop.stock("Zorblat Small", 50, rating=4.0), shop.stock("Zorblat Big", 80, rating=4.8)
    found = ask(db, "compare the first two", shown=[small.id, big.id])
    price, rating = found.comparison.rows[:2]
    assert found.comparison.product_ids == [small.id, big.id]
    assert (price.values, price.best, rating.best) == (["GH₵50", "GH₵80"], 0, 1)
    assert "GH₵30 less than the other" in found.reply
    assert ask(db, "how much is the second one", shown=[small.id, big.id]).reply == "It costs **GH₵80**."


def test_two_names_for_one_product_still_compare_two(db, shop):
    both = shop.stock("Zorblat Mirror Black and Gold", 50, rating=5)
    plain = shop.stock("Zorblat Mirror Gold", 80, rating=1)
    found = ask(db, "compare black zorblat and gold zorblat")
    assert found.comparison.product_ids == [both.id, plain.id]


def test_questions_about_the_product_on_the_screen(db, shop):
    product = shop.stock("Zorblat Gown", 50, stock=3, size_options=["S", "M"], color_options=["Blue"], is_returnable=False)
    about = {"type": "product", "product_id": product.id, "store_id": shop.id}
    for question, part in (
        ("Is this in stock?", "only 3 left"), ("does it come in large", "No, it does not come in size L"),
        ("do you have it in blue", "Yes"), ("can I return it", "not returnable"), ("who sells it", "Zuma Corner"),
    ):
        assert part in ask(db, question, about=about).reply, question


def test_an_order_is_told_to_its_owner_only(db, make_user, make_order):
    owner, other = make_user(), make_user()
    order = make_order(user=owner)
    mine = ask(db, "Where is my order?", owner)
    assert mine.order_ids == [str(order.id)]
    assert mine.suggested_actions[0].params == {"orderId": str(order.id)}
    theirs = ask(db, f"where is {order.order_number}", other)
    assert not theirs.order_ids and order.items[0].title not in theirs.reply if order.items else not theirs.order_ids
    assert "Log in" in ask(db, "Where is my order?").reply


def test_a_shopper_hears_nothing_about_selling(db, make_user):
    shopper = make_user()
    reply = ask(db, "How are my sales?", shopper, snapshot=AssistantUserSnapshot(is_vendor=False)).reply
    assert "sold" not in reply


QUESTIONS = {
    "How do I use a voucher at checkout?": "/Vouchers", "How do I start a return?": "/Returns",
    "I want to return my order": "/Returns", "I want to talk to a human": "/support/chat",
    "How do I book a service?": "/screens/services", "can i pay with momo": "/cart",
}


@pytest.mark.parametrize("question", QUESTIONS)
def test_how_odos_works(db, question):
    found = ask(db, question)
    assert found.suggested_actions[0].route.endswith(QUESTIONS[question])
    for gone in ("Browse Wallet", "Profile >", "store"):
        assert gone not in found.reply


def test_it_never_claims_to_have_told_support_itself(db):
    """Nothing reaches the team until the person opens the chat."""
    assert not ask(db, "I want to talk to a human").escalated_to_support


@pytest.mark.parametrize("question", ["I need a zorblat tailor", "someone to fix my sink"])
def test_work_is_looked_for_among_services(db, question):
    found = ask(db, question)
    assert found.suggested_actions[0].route == "/screens/services" and not found.products


def test_an_order_question_does_not_leak_into_the_next_search(db, shop):
    shop.stock("Zorblat Lamp", 90)
    assert ask(db, "What's new?", earlier=["What delivery options are there?"]).products
    assert ask(db, "cheapest", earlier=["zorblat", "where is my order"]).products[0].title == "Zorblat Lamp"


def test_it_says_there_is_no_cash_on_delivery(db):
    assert "doesn't take cash" in ask(db, "cash on delivery?").reply


@pytest.mark.parametrize(
    ("question", "is_booking"),
    [
        ("Can I book a plumber?", True), ("Book a cleaner", True), ("How do I cancel a booking?", True),
        ("a book about cooking", False), ("I want a cooking book", False), ("Do you sell books?", False),
        ("Can I buy a book on Ghana?", False), ("Looking for my book about yam", False),
    ],
)
def test_a_book_to_read_is_not_a_booking(db, question, is_booking):
    actions = ask(db, question).suggested_actions
    assert ("/screens/services" in [action.route for action in actions[:1]]) is is_booking


@pytest.mark.anyio
async def test_cards_and_questions_are_kept_with_the_conversation(db, make_user, shop):
    user = make_user()
    first, second = shop.stock("Zorblat One", 50), shop.stock("Zorblat Two", 80)
    said = await chat_with_assistant(db, user, AssistantChatRequest(message="zorblat"))
    chat = uuid.UUID(said.conversation_id)
    assert set(last_shown_products(db, chat)) == {first.id, second.id}
    saved = load_conversation_messages(db, chat)[-1]
    assert saved.products == said.products and saved.follow_ups == said.follow_ups
    both = await chat_with_assistant(db, user, AssistantChatRequest(message="compare the first two", conversation_id=chat))
    assert len(both.comparison.product_ids) == 2


def test_an_answer_saved_by_an_older_version_still_opens(db, make_user):
    chat = AssistantConversation(user_id=make_user().id)
    db.add(chat)
    db.flush()
    db.add(AssistantMessage(conversation_id=chat.id, role="assistant", content="Old words", metadata_json={"products": [{"id": "gone"}], "feedback_rating": 1}))
    db.flush()
    (message,) = load_conversation_messages(db, chat.id)
    assert (message.content, message.products, message.feedback_rating) == ("Old words", [], 1)


def test_the_ai_can_open_an_order(db, make_user, make_order):
    owner = make_user()
    order = make_order(user=owner)
    assert execute_assistant_tool(db, owner, name="get_order", args={"order_id": str(order.id)})["order_number"] == order.order_number
    assert "error" in execute_assistant_tool(db, make_user(), name="get_order", args={"order_id": str(order.id)})
    assert build_assistant_user_context(db, owner)[1].latest_order_id == str(order.id)


def test_a_reopened_chat_keeps_each_question_above_its_answer(db, make_user):
    chat = AssistantConversation(user_id=make_user().id)
    db.add(chat)
    db.flush()
    for turn in range(2):
        asked = datetime(2026, 12, 30, 12, turn, tzinfo=UTC)
        for role in ("assistant", "user"):
            db.add(
                AssistantMessage(conversation_id=chat.id, role=role, content=f"{role} {turn}", created_at=asked)
            )
    db.flush()
    order = ["user 0", "assistant 0", "user 1", "assistant 1"]
    assert [row["content"] for row in history_from_conversation(db, chat.id)] == order


@pytest.mark.anyio
async def test_an_ai_service_gives_the_words_and_odos_gives_the_facts(db, shop, monkeypatch):
    from app.services import assistant_service

    product, told = shop.stock("Zorblat Lamp", 90), {}

    async def written(**given):
        told.update(given)
        return {"reply": "Here is a lovely lamp."}

    monkeypatch.setattr(assistant_service, "assistant_is_enabled", lambda: True)
    monkeypatch.setattr(assistant_service, "_call_llm", written)
    said = await chat_with_assistant(db, None, AssistantChatRequest(message="zorblat"))
    assert (said.reply, [item.id for item in said.products]) == ("Here is a lovely lamp.", [product.id])
    assert "Zorblat Lamp | GH₵90" in told["catalog_context"]

    async def down(**_):
        raise RuntimeError("no answer")

    monkeypatch.setattr(assistant_service, "_call_llm", down)
    assert "Zorblat Lamp" in (await chat_with_assistant(db, None, AssistantChatRequest(message="zorblat"))).reply


@pytest.mark.parametrize(("costs_money", "allowed"), [(True, 20), (False, 200)])
def test_guests_on_one_network_get_room_when_answers_are_free(monkeypatch, costs_money, allowed):
    from fastapi import HTTPException, Request

    from app.core import rate_limit

    monkeypatch.setattr(rate_limit, "redis_is_enabled", lambda: False)
    monkeypatch.setattr(rate_limit, "_memory_hits", {})
    guest = Request({"type": "http", "headers": [], "client": ("203.0.113.7", 1)})
    for _ in range(allowed):
        rate_limit.limit_assistant_chat(guest, None, costs_money=costs_money)
    with pytest.raises(HTTPException) as refused:
        rate_limit.limit_assistant_chat(guest, None, costs_money=costs_money)
    assert refused.value.status_code == 429
