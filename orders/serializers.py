import re

from django.db import transaction
from rest_framework import serializers

from .models import Order, OrderItem, State, Location
from .stock import reserve_stock


class StateSerializer(serializers.ModelSerializer):
    class Meta:
        model = State
        fields = ['id', 'name', 'code', 'is_active']


class LocationSerializer(serializers.ModelSerializer):
    state = StateSerializer(read_only=True)
    state_id = serializers.PrimaryKeyRelatedField(
        queryset=State.objects.all(), source='state', write_only=True
    )

    class Meta:
        model = Location
        fields = ['id', 'state', 'state_id', 'name', 'delivery_fee', 'is_active']

    def validate_delivery_fee(self, value):
        if value < 0:
            raise serializers.ValidationError('Delivery fee cannot be negative.')
        return value


class OrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_image = serializers.ImageField(source='product.image', read_only=True)
    subtotal = serializers.ReadOnlyField()

    class Meta:
        model = OrderItem
        fields = ['id', 'product', 'product_name', 'product_image', 'quantity', 'price', 'subtotal']


def _payment_status(order):
    """'paid', 'failed', 'pending' (attempt started) or 'unpaid' (no attempt yet)."""
    statuses = {p.status for p in order.payments.all()}
    if 'successful' in statuses:
        return 'paid'
    if statuses & {'pending', 'processing'}:
        return 'pending'
    if statuses:
        return 'failed'
    return 'unpaid'


class OrderSerializer(serializers.ModelSerializer):
    """Full order view for admins and the buyer who owns it."""

    items = OrderItemSerializer(many=True, read_only=True)
    buyer_username = serializers.CharField(source='buyer.username', read_only=True, default=None)
    buyer_email = serializers.CharField(source='buyer.email', read_only=True, default=None)
    delivery_location_name = serializers.CharField(source='delivery_location.name', read_only=True, default=None)
    delivery_location_state = serializers.CharField(source='delivery_location.state.name', read_only=True, default=None)
    is_guest = serializers.BooleanField(read_only=True)
    payment_status = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'order_id', 'buyer', 'buyer_username', 'buyer_email', 'is_guest',
            'customer_name', 'customer_email', 'customer_phone',
            'status', 'payment_status', 'total_amount', 'shipping_address', 'delivery_location',
            'delivery_location_name', 'delivery_location_state', 'delivery_fee',
            'notes', 'items', 'created_at', 'updated_at'
        ]
        read_only_fields = fields

    def get_payment_status(self, order):
        return _payment_status(order)


class OrderTrackingSerializer(serializers.ModelSerializer):
    """What anyone holding the order number + contact (or access token) may see."""

    items = OrderItemSerializer(many=True, read_only=True)
    delivery_location_name = serializers.CharField(source='delivery_location.name', read_only=True, default=None)
    delivery_location_state = serializers.CharField(source='delivery_location.state.name', read_only=True, default=None)
    payment_status = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'order_id', 'customer_name', 'status', 'payment_status', 'total_amount',
            'delivery_fee', 'delivery_location_name', 'delivery_location_state',
            'items', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_payment_status(self, order):
        return _payment_status(order)


class OrderItemCreateSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=1, max_value=10000)


PHONE_RE = re.compile(r'^\+?[0-9][0-9\s-]{6,18}$')


class OrderCreateSerializer(serializers.ModelSerializer):
    items = OrderItemCreateSerializer(many=True)
    location_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    detailed_address = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=1000)
    customer_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    customer_email = serializers.EmailField(required=False, allow_blank=True)
    customer_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)

    class Meta:
        model = Order
        fields = [
            'items', 'location_id', 'detailed_address', 'notes',
            'customer_name', 'customer_email', 'customer_phone',
        ]

    def validate_items(self, items):
        if not items:
            raise serializers.ValidationError('Your basket is empty.')
        return items

    def validate_customer_phone(self, value):
        value = value.strip()
        if value and not PHONE_RE.match(value):
            raise serializers.ValidationError('Enter a valid phone number.')
        return value

    def validate(self, attrs):
        user = self.context['request'].user
        signed_in = bool(user and user.is_authenticated)

        name = (attrs.get('customer_name') or '').strip()
        email = (attrs.get('customer_email') or '').strip()
        phone = (attrs.get('customer_phone') or '').strip()

        # Signed-in buyers can fall back to their account details.
        if signed_in:
            name = name or user.get_full_name() or user.username
            email = email or user.email

        errors = {}
        if not name:
            errors['customer_name'] = 'Please tell us your name.'
        if not phone:
            errors['customer_phone'] = 'Please add a phone number so the rider can reach you.'
        if not signed_in and not email:
            errors['customer_email'] = 'Please add an email for your receipt and payment.'
        if errors:
            raise serializers.ValidationError(errors)

        attrs['customer_name'], attrs['customer_email'], attrs['customer_phone'] = name, email, phone
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        from products.models import Product

        items_data = validated_data.pop('items')
        location_id = validated_data.pop('location_id', None)
        detailed_address = validated_data.pop('detailed_address', '')

        user = self.context['request'].user
        buyer = user if user and user.is_authenticated else None

        delivery_location = None
        delivery_fee = 0
        if location_id:
            try:
                delivery_location = Location.objects.get(id=location_id, is_active=True)
                delivery_fee = delivery_location.delivery_fee
            except Location.DoesNotExist:
                raise serializers.ValidationError({'location_id': 'Please choose a valid delivery area.'})

        # Merge duplicate lines for the same product.
        wanted = {}
        for item in items_data:
            wanted[item['product_id']] = wanted.get(item['product_id'], 0) + item['quantity']

        products = Product.objects.in_bulk(list(wanted.keys()))
        missing = [pid for pid in wanted if pid not in products]
        if missing:
            raise serializers.ValidationError({'items': 'Some items in your basket are no longer available.'})

        total_amount = sum(products[pid].price * qty for pid, qty in wanted.items()) + delivery_fee

        order = Order.objects.create(
            buyer=buyer,
            customer_name=validated_data['customer_name'],
            customer_email=validated_data['customer_email'],
            customer_phone=validated_data['customer_phone'],
            total_amount=total_amount,
            shipping_address=detailed_address,
            delivery_location=delivery_location,
            delivery_fee=delivery_fee,
            notes=validated_data.get('notes', ''),
        )
        OrderItem.objects.bulk_create([
            OrderItem(order=order, product=products[pid], quantity=qty, price=products[pid].price)
            for pid, qty in wanted.items()
        ])

        # Locks the product rows and raises a friendly error if anything sold out meanwhile.
        reserve_stock(order)
        return order
