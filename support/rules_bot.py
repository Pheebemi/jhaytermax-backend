"""Free, rule-based chat assistant (no AI service, no API key, no cost).

It recognises what a customer is asking from keywords and answers from the shop's own data:
product prices and stock, pickup towns and fees, how to pay, how to order, the customer's
own orders, and contact details. Anything sensitive or unclear goes to a person:
complaints, damaged or missing items, refunds, payment problems, discounts, photos, an
explicit request for a person, or two messages in a row it didn't understand.

`answer(conversation)` returns {"reply", "handoff", "handoff_reason"} like the AI assistant.
"""
import re

from django.conf import settings

# Fallback replies start with this, so a second miss in a row hands over to a person.
NOT_SURE = "Sorry, I didn't quite get that."

STOPWORDS = set("""
a an and are as at be but by can do does for from get go got have how i if in is it its me my of on or
please pls price prices cost costs much many the to u want what when where which who why will with you your
hello hi hey good morning afternoon evening sell selling buy buying available availability stock left have
any some there this that these those is are was were kg bag bags one per each need would like know tell
""".split())


def _has(text, *words):
    return any(re.search(rf"\b{re.escape(w)}", text) for w in words)


def _naira(amount):
    return f"₦{float(amount):,.0f}"


def _words(text):
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text) if len(w) >= 3 and w not in STOPWORDS}


# --- Topics ------------------------------------------------------------------------------------

def _menu():
    return (
        "I can help with product prices and stock, pickup towns and fees, how to pay, how to order, "
        "and the status of your orders. Just ask, e.g. \"How much is Ofada rice?\" or \"Where is my order?\". "
        "To talk to our team, type \"person\"."
    )


def _products(text):
    from products.models import Product

    wanted = _words(text)
    if not wanted:
        return []
    scored = []
    for p in Product.objects.select_related("category", "category__parent"):
        names = _words(" ".join(filter(None, [
            p.name.lower(),
            p.category.name.lower() if p.category else "",
            p.category.parent.name.lower() if p.category and p.category.parent_id else "",
        ])))
        score = len(wanted & names)
        if score:
            scored.append((score, p.quantity > 0, p))
    scored.sort(key=lambda s: (-s[0], not s[1], s[2].name))
    best = scored[0][0] if scored else 0
    return [p for score, _, p in scored if score == best][:6]


def _product_reply(products):
    lines = []
    for p in products:
        stock = "sold out at the moment" if p.quantity <= 0 else f"{p.quantity} in stock"
        lines.append(f"• {p.name}: {_naira(p.price)} ({stock})")
    link = f"{settings.FRONTEND_URL}/product/?id={products[0].id}" if len(products) == 1 else f"{settings.FRONTEND_URL}/products"
    return "Here's what I found:\n" + "\n".join(lines) + f"\n\nYou can order here: {link}"


def _categories():
    from products.models import Category

    names = [c.name for c in Category.objects.filter(parent__isnull=True).order_by("name")]
    return ", ".join(names)


def _pickup(text):
    from orders.models import Location

    towns = list(Location.objects.filter(is_active=True, state__is_active=True).select_related("state").order_by("state__name", "name"))
    intro = (
        "We don't deliver to doorsteps yet. We send your order to the pickup point in your town "
        "(usually where the vehicles stop) and call you when it arrives."
    )
    if not towns:
        return intro + " At checkout, type your town and state, and we'll call you to agree the pickup point and transport fee."
    named = [t for t in towns if t.name.lower() in text or t.state.name.lower() in text]
    show = named or towns
    lines = []
    for t in show[:12]:
        fee = "free" if not t.delivery_fee else _naira(t.delivery_fee)
        spot = f", collect at {t.pickup_point}" if t.pickup_point else ""
        lines.append(f"• {t.name}, {t.state.name}: {fee}{spot}")
    more = f"\n…and {len(show) - 12} more towns at checkout." if len(show) > 12 else ""
    head = "Here's the fee for your area:" if named else "Towns we send to and the fee:"
    return f"{intro}\n\n{head}\n" + "\n".join(lines) + more


def _payment():
    from payments.models import BankAccount

    accounts = list(BankAccount.objects.filter(is_active=True))
    if not accounts:
        return None
    acc = "\n".join(f"• {a.bank_name}: {a.account_number} ({a.account_name})" for a in accounts)
    return (
        "You pay by bank transfer after placing your order:\n"
        f"{acc}\n\n"
        "Use your order number (e.g. ORD-1A2B3C4D) as the narration, then upload a screenshot of the receipt on the "
        "order's payment page. We check it and start packing. Card payment is coming soon. "
        "Unpaid orders are cancelled after 48 hours."
    )


def _how_to_order():
    return (
        "Ordering is easy:\n"
        "1. Create an account and confirm your email with the 6-digit code we send you.\n"
        "2. Add products to your cart.\n"
        "3. At checkout, choose your pickup town.\n"
        "4. Pay by bank transfer and upload your receipt.\n"
        f"Start here: {settings.FRONTEND_URL}/products"
    )


def _contact():
    return (
        f"You can reach us on WhatsApp or by phone at {settings.STORE_PHONE}, or email {settings.STORE_SUPPORT_EMAIL}. "
        "Or type \"person\" and a member of our team will reply right here."
    )


ORDER_STATUS = {
    "pending": "waiting for payment",
    "confirmed": "payment confirmed, being prepared",
    "processing": "being packed",
    "shipped": "on the way to your pickup point (we'll call you when it arrives)",
    "delivered": "picked up",
    "cancelled": "cancelled",
}


def _orders(conversation, text):
    from orders.serializers import _payment_status

    orders = list(conversation.customer.orders.order_by("-created_at")[:20])
    if not orders:
        return "You don't have any orders yet. " + _how_to_order()
    code = re.search(r"\bord-?([0-9a-f]{8})\b", text)
    if code:
        ref = f"ORD-{code.group(1).upper()}"
        picked = [o for o in orders if o.order_id.upper() == ref]
        if not picked:
            return f"I couldn't find order {ref} on your account. Please check the number, or type \"person\" for help."
    else:
        picked = orders[:3]
    lines = []
    for o in picked:
        pay = _payment_status(o)
        state = ORDER_STATUS.get(o.status, o.get_status_display())
        if o.status == "pending" and pay == "review":
            state = "we're checking your payment receipt"
        elif o.status == "pending" and pay == "failed":
            state = "payment receipt not confirmed: please upload a new one"
        lines.append(f"• {o.order_id} ({_naira(o.total_amount)}): {state}")
    return "Here's where your orders are:\n" + "\n".join(lines) + f"\n\nDetails and payment links: {settings.FRONTEND_URL}/buyer"


# --- Main --------------------------------------------------------------------------------------

def _handoff(reply, reason):
    return {"reply": reply, "handoff": True, "handoff_reason": reason}


def _say(reply):
    return {"reply": reply, "handoff": False, "handoff_reason": ""}


def answer(conversation):
    msgs = list(conversation.messages.order_by("-created_at", "-id")[:6])
    last = msgs[0] if msgs else None
    if not last or last.from_staff:
        return None
    text = " ".join((last.body or "").lower().split())
    team = "I've passed this to our team, and someone will reply here shortly."

    # 1. Things a person must handle.
    if last.image:
        return _handoff(f"Thanks for the photo. {team}", "Customer sent a photo.")
    if _has(text, "person", "human", "agent", "manager", "staff", "customer care", "customer service", "call me", "speak to", "talk to"):
        return _handoff(f"Of course! {team}", "Customer asked for a person.")
    if _has(text, "damage", "torn", "broke", "spoil", "rotten", "bad ", "missing", "wrong", "complain", "not happy",
            "refund", "money back", "cancel", "scam", "fraud", "not received", "haven't received", "havent received",
            "didn't receive", "didnt receive", "never received"):
        return _handoff(f"I'm sorry about this. {team} If you can, please share your order number and a photo.", "Complaint or refund request.")
    if _has(text, "paid", "transferred", "sent the money", "sent money", "debited") and _has(text, "not", "yet", "still", "confirm", "wrong", "reject", "fail"):
        return _handoff(f"Sorry for the wait. {team} Please include your order number.", "Payment problem.")
    if _has(text, "discount", "bulk", "wholesale", "negotiat", "cheaper", "reduce the price", "last price"):
        return _handoff(f"Good question for our team. {team}", "Discount or bulk pricing.")

    # 2. Small talk.
    if re.fullmatch(r"(hi|hello|hey|good (morning|afternoon|evening)|howdy|yo)[ !.?]*", text):
        name = (conversation.customer.first_name or "").strip()
        return _say(f"Hello{(' ' + name) if name else ''}! I'm the Jhaytermax assistant. " + _menu())
    if re.fullmatch(r"(thanks|thank you|thank u|ok|okay|alright|great|nice|cool|bye|goodbye)[ !.?]*", text):
        return _say("You're welcome! Anything else I can help with?")

    # 3. Shop questions.
    if re.search(r"\bord-?[0-9a-f]{8}\b", text) or _has(text, "my order", "order status", "track", "where is my", "when will", "arrive", "has my order"):
        return _say(_orders(conversation, text))
    if _has(text, "pay", "bank", "account number", "transfer", "receipt", "card", "paystack", "narration"):
        reply = _payment()
        return _say(reply) if reply else _handoff(f"{team}", "Payment details not set up.")
    if _has(text, "deliver", "pickup", "pick up", "pick-up", "collect", "town", "ship", "send to", "transport", "doorstep", "location", "fee"):
        return _say(_pickup(text))
    if _has(text, "how do i order", "how to order", "how can i order", "place an order", "sign up", "signup", "register",
            "account", "verify", "verification", "code"):
        return _say(_how_to_order())
    if _has(text, "phone", "whatsapp", "contact", "email", "number", "address", "office", "open", "hours"):
        return _say(_contact())

    products = _products(text)
    if products:
        return _say(_product_reply(products))
    if _has(text, "price", "how much", "cost", "sell", "have", "available", "stock", "buy"):
        cats = _categories()
        return _say(
            "I couldn't find that product by name. "
            + (f"We sell: {cats}. " if cats else "")
            + f"Browse everything here: {settings.FRONTEND_URL}/products, or type \"person\" to ask our team."
        )

    # 4. Didn't understand: try once, then hand over.
    previous_bot = next((m for m in msgs[1:] if m.from_bot), None)
    if previous_bot and previous_bot.body.startswith(NOT_SURE):
        return _handoff(f"Let me get someone to help. {team}", "The assistant couldn't understand the question.")
    return _say(f"{NOT_SURE} " + _menu())
