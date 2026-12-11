"""Emails to customers and the shop.

Every send happens after the database transaction commits and never raises:
if the mail server is down, the order still goes through and the failure is logged.

Customer emails: order placed (with how to pay), receipt received, payment
confirmed / not confirmed, out for delivery, delivered, cancelled.
Shop emails: new order, bank-transfer receipt to check.
"""
import logging
from html import escape

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q

logger = logging.getLogger("jhaytermax")

BRAND_GREEN = "#063612"
BRAND_GOLD = "#F8B533"


def naira(amount):
    return f"₦{float(amount):,.0f}"


def customer_email(order):
    return order.customer_email or getattr(order.buyer, "email", "") or ""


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
    return f"{settings.FRONTEND_URL}/admin/orders?open={order.id}"


def _render(title, paragraphs, button=None, footer="Jhaytermax Limited · Fresh from the farm, straight to your door."):
    """A plain-text body and a simple branded HTML version."""
    text = "\n\n".join([title, *paragraphs] + ([f"{button[0]}: {button[1]}"] if button else []) + ["--", footer])
    paras = "".join(
        f'<p style="margin:0 0 14px;line-height:1.55;color:#282828">{escape(p).replace(chr(10), "<br>")}</p>'
        for p in paragraphs
    )
    btn = (
        f'<p style="margin:22px 0"><a href="{escape(button[1])}" '
        f'style="background:{BRAND_GREEN};color:#fff;text-decoration:none;padding:12px 22px;border-radius:999px;'
        f'font-weight:600;display:inline-block">{escape(button[0])}</a></p>'
        if button else ""
    )
    html = (
        f'<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:0 auto;padding:24px">'
        f'<div style="border-top:4px solid {BRAND_GOLD};padding-top:18px">'
        f'<p style="margin:0 0 6px;font-size:13px;letter-spacing:2px;color:{BRAND_GREEN};font-weight:700">JHAYTERMAX</p>'
        f'<h1 style="margin:0 0 18px;font-size:22px;color:{BRAND_GREEN}">{escape(title)}</h1>'
        f"{paras}{btn}"
        f'<p style="margin:28px 0 0;font-size:12px;color:#777">{escape(footer)}</p>'
        f"</div></div>"
    )
    return text, html


def _send(subject, recipients, title, paragraphs, button=None):
    recipients = [r for r in recipients if r]
    if not recipients:
        return
    text, html = _render(title, paragraphs, button)

    def deliver():
        try:
            msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, recipients)
            msg.attach_alternative(html, "text/html")
            msg.send(fail_silently=False)
        except Exception:  # noqa: BLE001 - email must never break the shop
            logger.exception("Couldn't send email %r to %s", subject, recipients)

    transaction.on_commit(deliver)


def _items(order):
    return "\n".join(f"• {i.quantity} × {i.product.name}: {naira(i.subtotal)}" for i in order.items.all())


def _delivery(order):
    if not order.delivery_location_id:
        return "Delivery: to be arranged"
    loc = order.delivery_location
    fee = "free" if not order.delivery_fee else naira(order.delivery_fee)
    address = f"\n{order.shipping_address}" if order.shipping_address else ""
    return f"Delivery to {loc.name}, {loc.state.name} ({fee}){address}"


# --- Events --------------------------------------------------------------------------

def order_placed(order):
    from payments.models import BankAccount

    summary = f"{_items(order)}\n{_delivery(order)}\nTotal: {naira(order.total_amount)}"
    if order.payment_method == "manual":
        accounts = "\n".join(
            f"{a.bank_name}: {a.account_number} ({a.account_name})" for a in BankAccount.objects.filter(is_active=True)
        )
        how = (
            f"To pay, transfer {naira(order.total_amount)} to:\n{accounts}\n"
            f"Use {order.order_id} as the narration, then upload your receipt using the button below. "
            "We'll start packing as soon as we confirm it."
        )
        button = ("Upload your receipt", transfer_url(order))
    else:
        how = "Complete your payment online to confirm the order. You can check its progress any time."
        button = ("View your order", track_url(order))
    _send(
        f"Order {order.order_id} received",
        [customer_email(order)],
        f"Thanks for your order, {order.customer_name or 'there'}!",
        [f"We've received order {order.order_id}.", summary, how],
        button,
    )
    _send(
        f"New order {order.order_id}: {naira(order.total_amount)}",
        shop_recipients(),
        f"New order {order.order_id}",
        [
            f"{order.customer_name} · {order.customer_phone} · {customer_email(order)}",
            summary,
            "Payment: " + ("bank transfer (waiting for receipt)" if order.payment_method == "manual" else "online"),
        ],
        ("Open in dashboard", admin_order_url(order)),
    )


def receipt_received(payment):
    order = payment.order
    _send(
        f"We've got your receipt for {order.order_id}",
        [customer_email(order)],
        "Receipt received, thank you!",
        [
            f"We've received your transfer receipt for order {order.order_id} ({naira(payment.amount)}).",
            "Our team will confirm it shortly and then start packing your order.",
        ],
        ("Track your order", track_url(order)),
    )
    _send(
        f"Receipt to check: {order.order_id} ({naira(payment.amount)})",
        shop_recipients(),
        "A bank transfer receipt needs checking",
        [
            f"{order.customer_name} uploaded a receipt for {order.order_id}.",
            f"Expected amount: {naira(payment.amount)}"
            + (f"\nPaid from: {payment.payer_name}" if payment.payer_name else "")
            + (f"\nNote: {payment.customer_note}" if payment.customer_note else ""),
            "Check your bank app that the money arrived, then approve or reject it in the dashboard.",
        ],
        ("Review receipt", admin_order_url(order)),
    )


def payment_confirmed(order):
    _send(
        f"Payment confirmed for {order.order_id}",
        [customer_email(order)],
        "Payment confirmed",
        [
            f"Thank you! We've confirmed your payment for order {order.order_id}.",
            "We're now preparing your items and will let you know when they're on the way.",
        ],
        ("Track your order", track_url(order)),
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
            "Please check and upload a new receipt using the button below.",
        ],
        ("Upload a new receipt", transfer_url(order)),
    )


STATUS_MESSAGES = {
    "shipped": ("Your order is on its way", "Good news: order {ref} is out for delivery. Our rider will contact you on {phone}."),
    "delivered": ("Delivered", "Order {ref} has been delivered. Thank you for shopping with Jhaytermax!"),
    "cancelled": ("Order cancelled", "Order {ref} has been cancelled. If you've already paid, our team will contact you about a refund."),
}


def status_changed(order, old_status, new_status):
    if old_status == new_status or new_status not in STATUS_MESSAGES:
        return
    title, body = STATUS_MESSAGES[new_status]
    _send(
        f"{title}: {order.order_id}",
        [customer_email(order)],
        title,
        [body.format(ref=order.order_id, phone=order.customer_phone or "your phone number")],
        ("View your order", track_url(order)),
    )


def unpaid_order_cancelled(order, hours):
    _send(
        f"Order {order.order_id} cancelled (not paid)",
        [customer_email(order)],
        "Your order was cancelled",
        [
            f"We didn't receive payment for order {order.order_id} within {hours} hours, so it has been cancelled "
            "and the items returned to stock.",
            "You're welcome to place a new order any time.",
        ],
        ("Shop again", f"{settings.FRONTEND_URL}/products"),
    )
