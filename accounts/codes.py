"""Email verification codes.

A new account gets a 6-digit code by email. The code lasts 15 minutes, allows 5 tries,
and only a keyed hash of it is stored, so a database leak doesn't reveal live codes.
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import EmailCode

CODE_MINUTES = 15
MAX_ATTEMPTS = 5
RESEND_SECONDS = 60


def _hash(code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), code.encode(), hashlib.sha256).hexdigest()


def seconds_until_resend(user) -> int:
    last = EmailCode.objects.filter(user=user).first()
    if not last:
        return 0
    wait = RESEND_SECONDS - (timezone.now() - last.created_at).total_seconds()
    return max(0, int(wait + 0.999))


def send_code(user) -> None:
    """Replace any earlier code with a fresh one and email it."""
    from orders.notifications import verification_code

    code = f"{secrets.randbelow(1_000_000):06d}"
    EmailCode.objects.filter(user=user).delete()
    EmailCode.objects.create(
        user=user,
        email=user.email,
        code_hash=_hash(code),
        expires_at=timezone.now() + timedelta(minutes=CODE_MINUTES),
    )
    verification_code(user, code, CODE_MINUTES)


def check_code(user, code: str) -> str | None:
    """Returns None when the code is right (and marks the email verified), else a message."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    entry = EmailCode.objects.filter(user=user).first()
    if not entry or entry.email != user.email:
        return "Please ask for a new code."
    if entry.expires_at < timezone.now():
        return "That code has expired. Please ask for a new one."
    if entry.attempts >= MAX_ATTEMPTS:
        return "Too many wrong tries. Please ask for a new code."
    if len(code) != 6 or not hmac.compare_digest(entry.code_hash, _hash(code)):
        entry.attempts += 1
        entry.save(update_fields=["attempts"])
        left = MAX_ATTEMPTS - entry.attempts
        return f"That code isn't right. {left} tr{'y' if left == 1 else 'ies'} left." if left else "Too many wrong tries. Please ask for a new code."
    entry.delete()
    user.email_verified = True
    user.save(update_fields=["email_verified"])
    return None
