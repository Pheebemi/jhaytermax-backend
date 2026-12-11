"""Emails to customers and the shop.

Every send happens after the database transaction commits and never raises:
if the mail server is down, the order still goes through and the failure is logged.

Customer emails: order placed (with how to pay), receipt received, payment
confirmed / not confirmed, on the way to the pickup point, picked up, cancelled.
Shop emails: new order, bank-transfer receipt to check.

The HTML design lives in templates/emails/base.html; every email also has a
plain-text version for mail apps that don't show HTML.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

logger = logging.getLogger("jhaytermax")


def naira(amount):
    return f"₦{float(amount):,.0f}"


def customer_email(order):
    return order.customer_email or getattr(order.buyer, "email", "") or ""


def first_name(order):
    name = (order.customer_name or "").strip()
    return name.split()[0] if name else "there"


def shop_recipients():
    if settings.STORE_NOTIFY_EMAILS:
        return list(settings.STORE_NOTIFY_EMAILS)
    User = get_user_model()
    admins = User.objects.filter(Q(role="admin") | Q(is_staff=True) | Q(is_superuser=True), is_active=True)
    return sorted({u.email for u in admins if u.email})


def track_url(order):
    return f"{settings.FRONTEND_URL}/track?order={order.order_id}&token={order.access_token}"


def transfer_url(order):
    return f"{settings.FRONTEND_URL}/payment/manual?order_id={order.id}&order={order.order_id}&token={order.access_token}"


def admin_order_url(order):
    return f"{settings.FRONTEND_URL}/blue/orders?open={order.id}"


# --- Building blocks ------------------------------------------------------------------

STEPS = ["Order placed", "Payment confirmed", "On the way", "Picked up"]


def _steps(reached):
    """Progress tracker: steps before `reached` are done, `reached` is the current one."""
    if reached is None:
        return None
    return [
        {
            "label": label,
            "state": "done" if i < reached else "current" if i == reached else "todo",
            "next_reached": i + 1 <= reached,
        }
        for i, label in enumerate(STEPS)
    ]


def _summary(order):
    items = [
        {"qty": i.quantity, "name": i.product.name, "amount": naira(i.subtotal)}
        for i in order.items.select_related("product")
    ]
    if order.delivery_location_id:
        loc = order.delivery_location
        label = f"Pickup in {loc.name}, {loc.state.name}"
        fee = "Free" if not order.delivery_fee else naira(order.delivery_fee)
    else:
        label, fee = "Pickup point and fee", "Agreed by phone"
    return {
        "ref": order.order_id,
        "items": items,
        "delivery_label": label,
        "delivery_fee": fee,
        "address": (
            f"Collect at: {order.shipping_address}" if order.delivery_location_id else f"Customer's town: {order.shipping_address}"
        ) if order.shipping_address else "",
        "total": naira(order.total_amount),
    }


def _summary_text(summary):
    lines = ["Order summary"]
    lines += [f"• {i['qty']} × {i['name']}: {i['amount']}" for i in summary["items"]]
    lines.append(f"{summary['delivery_label']}: {summary['delivery_fee']}")
    if summary["address"]:
        lines.append(summary["address"])
    lines.append(f"Total: {summary['total']}")
    return "\n".join(lines)


def _store():
    return {
        "url": settings.FRONTEND_URL,
        "logo": settings.EMAIL_LOGO_URL,
        "email": settings.STORE_SUPPORT_EMAIL,
        "phone": settings.STORE_PHONE,
        "whatsapp": settings.STORE_WHATSAPP,
        "facebook": settings.STORE_FACEBOOK,
        "instagram": settings.STORE_INSTAGRAM,
    }


def _bank_panel(order):
    from payments.models import BankAccount

    rows = []
    for a in BankAccount.objects.filter(is_active=True):
        rows += [("Bank", a.bank_name), ("Account number", a.account_number), ("Account name", a.account_name)]
    rows += [("Amount", naira(order.total_amount)), ("Narration / reference", order.order_id)]
    return {
        "title": "Pay by bank transfer",
        "rows": rows,
        "note": "After paying, upload a screenshot of your receipt using the button below.",
    }


def _render(title, paragraphs, button=None, *, eyebrow=None, preheader=None, order=None, step=None,
            panel=None, details=None, audience="customer", tone=None, code=None, code_note=None):
    """Plain-text body plus the branded HTML version."""
    summary = _summary(order) if order is not None else None
    store = _store()

    text_parts = [title, *paragraphs]
    if code:
        text_parts.append(f"Your code: {code}" + (f"\n{code_note}" if code_note else ""))
    if panel:
        block = [panel["title"], *(f"{k}: {v}" for k, v in panel["rows"])]
        text_parts.append("\n".join(block + ([panel["note"]] if panel.get("note") else [])))
    if details:
        text_parts.append("\n".join(f"{k}: {v}" for k, v in details))
    if button:
        text_parts.append(f"{button[0]}: {button[1]}")
    if summary:
        text_parts.append(_summary_text(summary))
    if audience == "customer":
        text_parts.append(f"Need a hand? Reply to this email or WhatsApp us on {store['phone']}.")
    text = "\n\n".join([*text_parts, "--", f"Jhaytermax Limited · {store['url']}"])

    html = render_to_string("emails/base.html", {
        "title": title,
        "paragraphs": paragraphs,
        "button": {"label": button[0], "url": button[1]} if button else None,
        "eyebrow": eyebrow,
        "preheader": preheader or (paragraphs[0] if paragraphs else ""),
        "summary": summary,
        "steps": _steps(step),
        "panel": panel,
        "details": details,
        "audience": audience,
        "tone": tone,
        "code": code,
        "code_note": code_note,
        "store": store,
        "year": timezone.localdate().year,
    })
    return text, html


def _send(subject, recipients, title, paragraphs, button=None, **design):
    recipients = [r for r in recipients if r]
    if not recipients:
        return
    try:
        text, html = _render(title, paragraphs, button, **design)
    except Exception:  # noqa: BLE001 - a template problem must never break the shop
        logger.exception("Couldn't build email %r", subject)
        return
    is_customer = design.get("audience", "customer") == "customer"
    reply_to = [settings.STORE_SUPPORT_EMAIL] if is_customer and settings.STORE_SUPPORT_EMAIL else None

    def deliver():
        try:
            msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, recipients, reply_to=reply_to)
            msg.attach_alternative(html, "text/html")
            msg.send(fail_silently=False)
        except Exception:  # noqa: BLE001 - email must never break the shop
            logger.exception("Couldn't send email %r to %s", subject, recipients)

    transaction.on_commit(deliver)


# --- Events --------------------------------------------------------------------------

def order_placed(order):
    if order.payment_method == "manual":
        paragraphs = [
            f"Thank you for shopping with Jhaytermax! We've reserved your items under order {order.order_id}.",
            f"To confirm it, transfer {naira(order.total_amount)} to the account below. "
            "We'll start packing as soon as we've checked your receipt.",
        ]
        panel = _bank_panel(order)
        button = ("Upload your receipt", transfer_url(order))
        preheader = f"Transfer {naira(order.total_amount)} and upload your receipt to confirm order {order.order_id}."
    else:
        paragraphs = [
            f"Thank you for shopping with Jhaytermax! We've received order {order.order_id}.",
            "Complete your payment online to confirm it. You can check its progress any time.",
        ]
        panel = None
        button = ("View your order", track_url(order))
        preheader = None
    _send(
        f"Order {order.order_id} received 🧺",
        [customer_email(order)],
        f"Thanks for your order, {first_name(order)}!",
        paragraphs,
        button,
        eyebrow="Order received",
        preheader=preheader,
        order=order,
        step=0,
        panel=panel,
    )
    _send(
        f"New order {order.order_id}: {naira(order.total_amount)}",
        shop_recipients(),
        f"New order {order.order_id}",
        [
            "A new order just came in. "
            + ("The customer will pay by bank transfer; you'll get another email when they upload the receipt."
               if order.payment_method == "manual" else "The customer is paying online."),
        ],
        ("Open in dashboard", admin_order_url(order)),
        eyebrow="New order",
        order=order,
        details=[
            ("Customer", order.customer_name or "-"),
            ("Phone", order.customer_phone or "-"),
            ("Email", customer_email(order) or "-"),
            ("Payment", "Bank transfer" if order.payment_method == "manual" else "Online"),
        ],
        audience="shop",
    )


def receipt_received(payment):
    order = payment.order
    _send(
        f"We've got your receipt for {order.order_id}",
        [customer_email(order)],
        "Receipt received, thank you!",
        [
            f"We've received your transfer receipt for order {order.order_id} ({naira(payment.amount)}).",
            "Our team is checking it now. Once it's confirmed we'll start packing and email you right away.",
        ],
        ("Track your order", track_url(order)),
        eyebrow="Checking your payment",
        order=order,
        step=1,
    )
    details = [("Customer", order.customer_name or "-"), ("Expected amount", naira(payment.amount))]
    if payment.payer_name:
        details.append(("Paid from", payment.payer_name))
    if payment.customer_note:
        details.append(("Note", payment.customer_note))
    _send(
        f"Receipt to check: {order.order_id} ({naira(payment.amount)})",
        shop_recipients(),
        "A bank transfer receipt needs checking",
        [
            f"{order.customer_name or 'A customer'} uploaded a receipt for {order.order_id}.",
            "Check your bank app that the money arrived, then approve or reject it in the dashboard.",
        ],
        ("Review receipt", admin_order_url(order)),
        eyebrow="Action needed",
        details=details,
        audience="shop",
    )


def payment_confirmed(order):
    _send(
        f"Payment confirmed for {order.order_id} ✅",
        [customer_email(order)],
        "Payment confirmed. We're packing!",
        [
            f"Thank you, {first_name(order)}! We've confirmed your payment for order {order.order_id}.",
            "We're now preparing your items with care and will let you know the moment they're on the way.",
        ],
        ("Track your order", track_url(order)),
        eyebrow="Payment confirmed",
        order=order,
        step=1,
    )


def payment_rejected(payment):
    order = payment.order
    _send(
        f"We couldn't confirm your payment for {order.order_id}",
        [customer_email(order)],
        "We couldn't confirm your transfer",
        [
            f"We checked the receipt you sent for order {order.order_id} but couldn't confirm the payment.",
            f"Reason: {payment.failure_reason}",
            "Please check the details and upload a new receipt. Your items are still reserved for now.",
        ],
        ("Upload a new receipt", transfer_url(order)),
        eyebrow="Action needed",
        tone="alert",
        panel=_bank_panel(order),
    )


STATUS_MESSAGES = {
    "shipped": {
        "subject": "Your order is on its way 🚚",
        "title": "Your order is on its way!",
        "eyebrow": "On the way to your town",
        "body": "Good news, {name}: order {ref} is on its way to your pickup point{place}. "
                "We'll call you on {phone} as soon as it arrives so you can collect it.",
        "step": 2,
    },
    "delivered": {
        "subject": "Picked up. Enjoy! 🎉",
        "title": "Collected. Enjoy!",
        "eyebrow": "Picked up",
        "body": "Order {ref} has been collected. Thank you for shopping with Jhaytermax, {name}. We hope to see you again soon!",
        "step": 3,
    },
    "cancelled": {
        "subject": "Order cancelled",
        "title": "Your order was cancelled",
        "eyebrow": "Order cancelled",
        "body": "Order {ref} has been cancelled. If you've already paid, our team will contact you about a refund.",
        "step": None,
    },
}


def _place(order):
    """' in Ojota, Lagos (Ojota motor park)' or '' when unknown."""
    if not order.delivery_location_id:
        return ""
    loc = order.delivery_location
    spot = f" ({order.shipping_address})" if order.shipping_address else ""
    return f" in {loc.name}, {loc.state.name}{spot}"


def status_changed(order, old_status, new_status):
    if old_status == new_status or new_status not in STATUS_MESSAGES:
        return
    m = STATUS_MESSAGES[new_status]
    _send(
        f"{m['subject']} ({order.order_id})",
        [customer_email(order)],
        m["title"],
        [m["body"].format(ref=order.order_id, name=first_name(order), phone=order.customer_phone or "your phone number",
                          place=_place(order))],
        ("Shop again", f"{settings.FRONTEND_URL}/products") if new_status == "delivered" else ("View your order", track_url(order)),
        eyebrow=m["eyebrow"],
        tone="alert" if new_status == "cancelled" else None,
        order=order,
        step=m["step"],
    )


def unpaid_order_cancelled(order, hours):
    _send(
        f"Order {order.order_id} cancelled (not paid)",
        [customer_email(order)],
        "Your order was cancelled",
        [
            f"We didn't receive payment for order {order.order_id} within {hours} hours, so it has been cancelled "
            "and the items returned to stock.",
            "No problem. You're welcome to place a new order any time.",
        ],
        ("Shop again", f"{settings.FRONTEND_URL}/products"),
        eyebrow="Order cancelled",
        tone="alert",
        order=order,
    )


def verification_code(user, code, minutes):
    name = (user.first_name or "").strip() or "there"
    _send(
        f"{code} is your Jhaytermax code",
        [user.email],
        f"Welcome to Jhaytermax, {name}!",
        [
            "Thanks for creating an account. Tap the button below to confirm your email address, "
            "or type the code on the website. Once it's confirmed you can place orders and we'll keep you updated here.",
        ],
        ("Confirm my email", f"{settings.FRONTEND_URL}/verify-email?code={code}"),
        eyebrow="Confirm your email",
        preheader=f"Your code is {code}. It expires in {minutes} minutes.",
        code=code,
        code_note=f"This code expires in {minutes} minutes. If you didn't create a Jhaytermax account, you can ignore this email.",
    )
