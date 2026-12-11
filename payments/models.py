import os
import uuid

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models

from .storage import private_storage


def proof_upload_path(instance, filename):
    """Random, unguessable file names: proofs can contain the payer's bank details."""
    ext = os.path.splitext(filename)[1].lower() or '.jpg'
    return f"payment_proofs/{uuid.uuid4().hex}{ext}"


class BankAccount(models.Model):
    """An account customers can pay into by bank transfer. Managed in the admin dashboard."""

    bank_name = models.CharField(max_length=100)
    account_name = models.CharField(max_length=150)
    account_number = models.CharField(
        max_length=10,
        validators=[RegexValidator(r'^\d{10}$', 'Nigerian account numbers (NUBAN) are 10 digits.')],
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        unique_together = [['bank_name', 'account_number']]

    def __str__(self):
        return f"{self.bank_name} {self.account_number} ({self.account_name})"


class Payment(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('successful', 'Successful'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]

    PAYMENT_METHOD_CHOICES = [
        ('card', 'Card'),
        ('bank_transfer', 'Bank Transfer'),
        ('mobile_money', 'Mobile Money'),
        ('ussd', 'USSD'),
    ]

    PROVIDER_CHOICES = [
        ('flutterwave', 'Flutterwave'),
        ('paystack', 'Paystack'),
        ('manual', 'Bank transfer (manual)'),
    ]

    # Existing rows were all Flutterwave; new payments use settings.PAYMENT_PROVIDER.
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, default='flutterwave')
    order = models.ForeignKey('orders.Order', on_delete=models.CASCADE, related_name='payments')
    # Null when a guest pays.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name='payments', null=True, blank=True
    )
    # What the customer is charged: the order total plus `fee` when fees are passed on.
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    fee = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Payment fee paid by the customer')
    currency = models.CharField(max_length=3, default='NGN')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    
    # Flutterwave fields
    tx_ref = models.CharField(max_length=100, unique=True, db_index=True, blank=True, null=True)
    flw_ref = models.CharField(max_length=100, unique=True, db_index=True, blank=True, null=True)
    transaction_id = models.CharField(max_length=100, unique=True, db_index=True, blank=True, null=True)
    
    # Customer info
    customer_email = models.EmailField()
    customer_name = models.CharField(max_length=255)
    customer_phone = models.CharField(max_length=20, blank=True)
    
    # Additional data
    metadata = models.JSONField(default=dict, blank=True)
    failure_reason = models.TextField(blank=True)
    webhook_data = models.JSONField(default=dict, blank=True)
    
    # Manual bank transfers: the customer uploads proof, an admin approves or rejects it.
    # While waiting for review the payment's status is 'processing'.
    # Private: stored outside MEDIA_ROOT and only served through an authenticated endpoint.
    proof = models.FileField(upload_to=proof_upload_path, storage=private_storage, blank=True, null=True)
    payer_name = models.CharField(max_length=150, blank=True, help_text='Name on the account the customer paid from')
    customer_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name='reviewed_payments', null=True, blank=True
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def awaiting_review(self):
        return self.provider == 'manual' and self.status == 'processing'

    def __str__(self):
        return f"{self.order.order_id} - {self.amount} {self.currency} - {self.status}"
