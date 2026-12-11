"""Paystack payments.

Flow
1. `initiate_paystack_payment` creates a Payment and asks Paystack for a checkout
   link. If fees are passed on, the customer is charged the order total plus
   Paystack's fee, so the store still receives the full order total.
2. The customer pays on Paystack and is sent back to PAYSTACK_CALLBACK_URL with
   ?reference=..., and the site calls `verify_paystack_payment`.
3. Paystack also POSTs a signed `charge.success` webhook; we re-check the
   transaction with Paystack's API instead of trusting the webhook body.

A payment only counts as successful if Paystack reports success for the exact
amount (in kobo) and currency we asked for.
"""
import hashlib
import hmac
import uuid
from decimal import ROUND_CEILING, Decimal

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

API = "https://api.paystack.co"
CURRENCY = "NGN"


class PaymentError(Exception):
    pass


# --- Fees -----------------------------------------------------------------

def _fee_config():
    return (
        Decimal(str(settings.PAYSTACK_FEE_PERCENT)) / 100,
        Decimal(str(settings.PAYSTACK_FEE_FLAT)),
        Decimal(str(settings.PAYSTACK_FEE_FLAT_WAIVED_UNDER)),
        Decimal(str(settings.PAYSTACK_FEE_CAP)),
    )


def paystack_charge(gross):
    """What Paystack deducts from a payment of `gross` naira."""
    pct, flat, waive_under, cap = _fee_config()
    fee = gross * pct + (flat if gross >= waive_under else 0)
    return min(fee, cap)


def customer_fee(amount):
    """The fee to add so that, after Paystack's cut, the store receives `amount`.

    Returns a whole-naira amount (rounded up, so the store never comes up short).
    Zero if fees aren't passed on to customers.
    """
    amount = Decimal(str(amount))
    if amount <= 0 or not settings.PAYSTACK_PASS_FEES_TO_CUSTOMER:
        return Decimal("0")
    pct, flat, waive_under, cap = _fee_config()

    gross = amount / (1 - pct)  # no flat fee below the threshold
    if gross >= waive_under:
        gross = (amount + flat) / (1 - pct)
    if gross - amount > cap:
        gross = amount + cap
    gross = gross.quantize(Decimal("1"), rounding=ROUND_CEILING)
    # Rounding and the threshold can leave us a naira or so short; top up.
    while gross - paystack_charge(gross) < amount:
        gross += 1
    return gross - amount


# --- API helpers ------------------------------------------------------------

def _headers():
    if not settings.PAYSTACK_SECRET_KEY:
        raise PaymentError("Online payment isn't set up yet. Please contact the store.")
    return {"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}


def _kobo(naira):
    return int((Decimal(str(naira)) * 100).to_integral_value())


def generate_reference(order_id):
    return f"JHAYTERMAX-{order_id}-{uuid.uuid4().hex[:10].upper()}"


def initiate_paystack_payment(order, customer_email, customer_name, customer_phone=None):
    from .models import Payment

    fee = customer_fee(order.total_amount)
    charge = Decimal(order.total_amount) + fee
    reference = generate_reference(order.id)

    payment = Payment.objects.create(
        provider="paystack",
        order=order,
        user=order.buyer,
        amount=charge,
        fee=fee,
        currency=CURRENCY,
        tx_ref=reference,
        customer_email=customer_email,
        customer_name=customer_name,
        customer_phone=customer_phone or "",
        status="pending",
        metadata={"order_total": str(order.total_amount), "fee": str(fee)},
    )

    payload = {
        "email": customer_email,
        "amount": _kobo(charge),
        "currency": CURRENCY,
        "reference": reference,
        "callback_url": settings.PAYSTACK_CALLBACK_URL,
        "metadata": {
            "order_id": order.id,
            "order_ref": order.order_id,
            "custom_fields": [
                {"display_name": "Order", "variable_name": "order_ref", "value": order.order_id},
                {"display_name": "Customer", "variable_name": "customer_name", "value": customer_name},
                {"display_name": "Payment fee", "variable_name": "fee", "value": f"NGN {fee}"},
            ],
        },
    }
    try:
        resp = requests.post(f"{API}/transaction/initialize", headers=_headers(), json=payload, timeout=30)
        data = resp.json()
    except PaymentError as exc:
        payment.status, payment.failure_reason = "failed", str(exc)
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        raise
    except (requests.RequestException, ValueError) as exc:
        payment.status, payment.failure_reason = "failed", f"Couldn't reach Paystack: {exc}"
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        raise PaymentError("We couldn't reach the payment service. Please try again.")

    if not data.get("status"):
        payment.status, payment.failure_reason = "failed", data.get("message", "Initialisation failed")
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        raise PaymentError(data.get("message") or "We couldn't start the payment.")

    payment.metadata = {**payment.metadata, "access_code": data["data"].get("access_code")}
    payment.save(update_fields=["metadata", "updated_at"])
    return payment, data["data"]["authorization_url"]


def verify_paystack_payment(reference):
    """Ask Paystack for the transaction's real status and update the Payment."""
    from .models import Payment
    from .utils import mark_order_paid

    try:
        payment = Payment.objects.select_related("order").get(tx_ref=reference, provider="paystack")
    except Payment.DoesNotExist:
        raise PaymentError("Payment not found")
    if payment.status == "successful":
        return payment

    try:
        resp = requests.get(f"{API}/transaction/verify/{reference}", headers=_headers(), timeout=30)
        data = resp.json()
    except (requests.RequestException, ValueError):
        raise PaymentError("We couldn't reach the payment service. Please check again in a moment.")

    tx = data.get("data") or {}
    if not data.get("status") or not tx:
        # Unknown to Paystack yet (e.g. customer closed the page early).
        raise PaymentError("Transaction not yet available. Please check again in a moment.")

    tx_status = (tx.get("status") or "").lower()
    payment.webhook_data = tx
    payment.transaction_id = str(tx.get("id") or "") or None
    payment.payment_method = (tx.get("channel") or "")[:20]

    if tx_status == "success":
        expected = _kobo(payment.amount)
        if tx.get("amount") != expected or (tx.get("currency") or CURRENCY) != payment.currency:
            payment.status = "failed"
            payment.failure_reason = (
                f"Amount mismatch: expected {expected} kobo {payment.currency}, "
                f"got {tx.get('amount')} {tx.get('currency')}"
            )
        else:
            payment.status = "successful"
            payment.paid_at = parse_datetime(tx.get("paid_at") or "") or timezone.now()
    elif tx_status in ("failed", "reversed"):
        payment.status = "failed"
        payment.failure_reason = tx.get("gateway_response") or f"Payment {tx_status}"
    elif tx_status == "abandoned":
        payment.status = "cancelled"
        payment.failure_reason = "The payment was not completed."
    else:  # ongoing, pending, processing, queued
        payment.status = "processing"

    payment.save()
    if payment.status == "successful":
        mark_order_paid(payment)
    return payment


def valid_webhook_signature(raw_body, signature):
    """Paystack signs webhooks with HMAC-SHA512 of the raw body using the secret key."""
    if not settings.PAYSTACK_SECRET_KEY or not signature:
        return False
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def fee_quote(amount):
    fee = customer_fee(amount)
    return {
        "provider": "paystack",
        "passes_fee_to_customer": bool(settings.PAYSTACK_PASS_FEES_TO_CUSTOMER),
        "amount": float(Decimal(str(amount))),
        "fee": float(fee),
        "total": float(Decimal(str(amount)) + fee),
    }


__all__ = [
    "PaymentError",
    "customer_fee",
    "fee_quote",
    "initiate_paystack_payment",
    "paystack_charge",
    "valid_webhook_signature",
    "verify_paystack_payment",
]
