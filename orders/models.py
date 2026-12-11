from django.db import models
from django.conf import settings
import secrets
import uuid


def generate_access_token():
    return secrets.token_urlsafe(24)


class State(models.Model):
    name = models.CharField(max_length=100, unique=True)
    code = models.CharField(max_length=10, unique=True, blank=True, help_text="State code (e.g., 'LA' for Lagos)")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Location(models.Model):
    state = models.ForeignKey(State, on_delete=models.CASCADE, related_name='locations')
    name = models.CharField(max_length=200)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Delivery fee in NGN')
    # No doorstep delivery yet: orders are dropped where vehicles stop in this town.
    pickup_point = models.CharField(
        max_length=255, blank=True,
        help_text="Where customers collect orders, e.g. 'Ojota motor park, beside the main gate'",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['state__name', 'name']
        unique_together = [['state', 'name']]

    def __str__(self):
        return f"{self.state.name} - {self.name}"


class Order(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('confirmed', 'Confirmed'),
        ('processing', 'Processing'),
        ('shipped', 'Shipped'),
        ('delivered', 'Delivered'),
        ('cancelled', 'Cancelled'),
    ]

    order_id = models.CharField(max_length=20, unique=True, db_index=True)
    # Null for guest checkouts. Orders are kept if an account is later deleted.
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name='orders', null=True, blank=True
    )
    # Contact details captured at checkout, for guests and signed-in buyers alike.
    customer_name = models.CharField(max_length=255, blank=True)
    customer_email = models.EmailField(blank=True, db_index=True)
    customer_phone = models.CharField(max_length=20, blank=True, db_index=True)
    # Secret handed to whoever placed the order; lets a guest pay for and track it.
    access_token = models.CharField(max_length=64, default=generate_access_token, editable=False)
    # True while this order's items are subtracted from product stock.
    stock_reserved = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    PAYMENT_METHOD_CHOICES = [
        ('manual', 'Bank transfer'),
        ('paystack', 'Card / Paystack'),
    ]
    # How the customer chose to pay at checkout (blank for older orders).
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    shipping_address = models.TextField(blank=True, help_text='Pickup point (or delivery address on older orders) at the time of the order')
    delivery_location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name='orders', null=True, blank=True)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Delivery fee at time of order')
    notes = models.TextField(blank=True, help_text='Order notes or special instructions')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.order_id:
            self.order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
        super().save(*args, **kwargs)

    @property
    def is_guest(self):
        return self.buyer_id is None

    @property
    def is_paid(self):
        return self.payments.filter(status='successful').exists()

    def __str__(self):
        who = self.buyer.username if self.buyer else (self.customer_name or self.customer_email or 'guest')
        return f"{self.order_id} - {who}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='order_items')
    quantity = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=12, decimal_places=2, help_text='Price at time of order')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    @property
    def subtotal(self):
        if self.quantity is None or self.price is None:
            return 0
        return self.quantity * self.price

    def __str__(self):
        return f"{self.order.order_id} - {self.product.name} x{self.quantity}"
