"""Which payment methods customers can choose right now."""
from django.conf import settings


def paystack_enabled():
    return settings.PAYMENT_PROVIDER == "paystack" and bool(settings.PAYSTACK_SECRET_KEY)


def manual_enabled():
    from .models import BankAccount

    return BankAccount.objects.filter(is_active=True).exists()


def payment_options():
    return {
        "manual": {
            "enabled": manual_enabled(),
            "label": "Bank transfer",
            "description": "Transfer to our account, then upload your receipt. No extra fee.",
        },
        "paystack": {
            "enabled": paystack_enabled(),
            "label": "Card, bank or USSD (Paystack)",
            "description": "Pay instantly online. A small payment fee applies."
            if paystack_enabled() else "Coming soon.",
            "passes_fee_to_customer": bool(settings.PAYSTACK_PASS_FEES_TO_CUSTOMER),
        },
    }
