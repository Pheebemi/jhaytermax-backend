"""Manual bank-transfer payments.

1. At checkout the customer picks "Bank transfer" and sees the store's account(s).
2. After paying they upload a screenshot or receipt (`submit_manual_payment`).
   The payment is then 'processing', i.e. waiting for an admin to check it.
3. An admin approves it (payment successful, order confirmed and ready to pack)
   or rejects it with a reason the customer sees, so they can upload again.
"""
import io
import uuid

from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_PROOF_BYTES = 10 * 1024 * 1024
MAX_PROOF_SIDE = 2000
MAX_UPLOADS_PER_ORDER = 10


class ProofProblem(ValueError):
    pass


def clean_proof(upload):
    """Accept a screenshot/photo (normalised to JPEG) or a PDF receipt."""
    if not upload:
        raise ProofProblem("Please attach a screenshot or photo of your transfer receipt.")
    if upload.size > MAX_PROOF_BYTES:
        raise ProofProblem("That file is over 10 MB. Please upload a smaller screenshot.")

    upload.seek(0)
    head = upload.read(5)
    upload.seek(0)
    if head == b"%PDF-":
        upload.seek(0)
        return ContentFile(upload.read(), name="receipt.pdf")

    try:
        image = Image.open(upload)
        image.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ProofProblem("We couldn't open that file. Please upload a screenshot (JPG or PNG) or a PDF receipt.")

    if getattr(image, "is_animated", False):
        image.seek(0)
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        image = flat
    elif image.mode != "RGB":
        image = image.convert("RGB")
    image.thumbnail((MAX_PROOF_SIDE, MAX_PROOF_SIDE), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88, optimize=True)
    return ContentFile(out.getvalue(), name="receipt.jpg")


def submit_manual_payment(order, proof, payer_name="", note=""):
    """Record (or replace) the customer's proof of transfer for review."""
    from .models import Payment

    if order.payments.filter(provider="manual").count() >= MAX_UPLOADS_PER_ORDER:
        raise ProofProblem("Too many uploads for this order. Please contact the store.")

    cleaned = clean_proof(proof)

    # Re-uploading while still waiting for review replaces the earlier proof.
    payment = order.payments.filter(provider="manual", status="processing").first()
    if payment:
        old = payment.proof.name if payment.proof else None
        payment.proof.save(cleaned.name, cleaned, save=False)
        if old and old != payment.proof.name:
            payment.proof.storage.delete(old)
        payment.payer_name = payer_name
        payment.customer_note = note
        payment.save()
        return payment

    payment = Payment(
        provider="manual",
        order=order,
        user=order.buyer,
        amount=order.total_amount,
        fee=0,
        currency="NGN",
        status="processing",
        payment_method="bank_transfer",
        tx_ref=f"MANUAL-{order.id}-{uuid.uuid4().hex[:8].upper()}",
        customer_email=order.customer_email or getattr(order.buyer, "email", ""),
        customer_name=order.customer_name or getattr(order.buyer, "username", ""),
        customer_phone=order.customer_phone,
        payer_name=payer_name,
        customer_note=note,
    )
    payment.proof.save(cleaned.name, cleaned, save=False)
    payment.save()
    return payment


def review_manual_payment(payment, approve, admin, note=""):
    from .utils import mark_order_paid

    if not payment.awaiting_review:
        raise ProofProblem("This payment has already been reviewed.")
    payment.reviewed_by = admin
    payment.reviewed_at = timezone.now()
    payment.review_note = note
    if approve:
        if payment.order.is_paid:
            raise ProofProblem("This order is already marked as paid.")
        payment.status = "successful"
        payment.paid_at = timezone.now()
        payment.failure_reason = ""
    else:
        payment.status = "failed"
        payment.failure_reason = note or "We couldn't confirm this transfer."
    payment.save()
    if approve:
        mark_order_paid(payment)
    else:
        from orders import notifications

        notifications.payment_rejected(payment)
    return payment
