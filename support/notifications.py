"""Email alerts for the live chat, sent only when someone isn't already looking."""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

ACTIVE_WINDOW = timedelta(minutes=2)


def _preview(message):
    text = (message.body or "").strip()
    if message.image and text:
        return f"{text}\n(Photo attached)"
    return text or "(Photo attached)"


def customer_wrote(conversation, message, first_message):
    """Tell the shop, unless staff already had unread messages waiting in this chat."""
    from orders.notifications import _send, shop_recipients

    if not first_message:
        earlier_unread = conversation.messages.filter(from_staff=False).exclude(pk=message.pk)
        if conversation.staff_read_at:
            earlier_unread = earlier_unread.filter(created_at__gt=conversation.staff_read_at)
        if earlier_unread.exists():
            return
    customer = conversation.customer
    name = f"{customer.first_name} {customer.last_name}".strip() or customer.email
    details = [("Customer", name), ("Email", customer.email or "-")]
    if conversation.order_id:
        details.append(("About order", conversation.order.order_id))
    _send(
        f"{'New chat' if first_message else 'New message'} from {name}",
        shop_recipients(),
        f"{name} sent a message",
        [_preview(message)],
        ("Reply in the dashboard", f"{settings.FRONTEND_URL}/blue/chats?open={conversation.pk}"),
        eyebrow="Live chat",
        details=details,
        audience="shop",
    )


def staff_replied(conversation, message):
    """Email the customer about a reply, unless they're in the chat right now or already have one unread."""
    from orders.notifications import _send

    now = timezone.now()
    seen = conversation.customer_read_at
    if seen and now - seen < ACTIVE_WINDOW:
        return
    earlier_unread = conversation.messages.filter(from_staff=True).exclude(pk=message.pk)
    if seen:
        earlier_unread = earlier_unread.filter(created_at__gt=seen)
    if earlier_unread.exists():
        return
    customer = conversation.customer
    if not customer.email:
        return
    _send(
        "You have a reply from Jhaytermax",
        [customer.email],
        "We've replied to your message",
        [_preview(message)],
        ("Open the chat", f"{settings.FRONTEND_URL}/?chat=open"),
        eyebrow="Live chat",
    )


def handed_off(conversation, reason):
    """The assistant (or the customer) passed the chat to a person: tell the shop."""
    from orders.notifications import _send, shop_recipients

    customer = conversation.customer
    name = f"{customer.first_name} {customer.last_name}".strip() or customer.email
    last = conversation.messages.filter(from_staff=False).order_by("-created_at", "-id").first()
    details = [("Customer", name), ("Email", customer.email or "-"), ("Why", reason or "-")]
    if conversation.order_id:
        details.append(("About order", conversation.order.order_id))
    _send(
        f"Chat needs you: {name}",
        shop_recipients(),
        f"{name} needs a person in the chat",
        [f"The assistant passed this chat to the team. Last message from the customer:\n{_preview(last)}" if last
         else "The assistant passed this chat to the team."],
        ("Reply in the dashboard", f"{settings.FRONTEND_URL}/blue/chats?open={conversation.pk}"),
        eyebrow="Live chat",
        details=details,
        audience="shop",
    )
