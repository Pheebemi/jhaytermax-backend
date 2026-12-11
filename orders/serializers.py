import re

from django.db import transaction
from rest_framework import serializers

from accounts.permissions import is_site_admin

from .models import Order, OrderItem, State, Location
from .stock import reserve_stock


# Official ISO 3166-2:NG codes; used to fill in the code when an admin adds a state.
NIGERIAN_STATES = {
    'Abia': 'AB', 'Adamawa': 'AD', 'Akwa Ibom': 'AK', 'Anambra': 'AN', 'Bauchi': 'BA',
    'Bayelsa': 'BY', 'Benue': 'BE', 'Borno': 'BO', 'Cross River': 'CR', 'Delta': 'DE',
    'Ebonyi': 'EB', 'Edo': 'ED', 'Ekiti': 'EK', 'Enugu': 'EN', 'FCT (Abuja)': 'FC',
    'Gombe': 'GO', 'Imo': 'IM', 'Jigawa': 'JI', 'Kaduna': 'KD', 'Kano': 'KN',
    'Katsina': 'KT', 'Kebbi': 'KE', 'Kogi': 'KO', 'Kwara': 'KW', 'Lagos': 'LA',
    'Nasarawa': 'NA', 'Niger': 'NI', 'Ogun': 'OG', 'Ondo': 'ON', 'Osun': 'OS',
    'Oyo': 'OY', 'Plateau': 'PL', 'Rivers': 'RI', 'Sokoto': 'SO', 'Taraba': 'TA',
    'Yobe': 'YO', 'Zamfara': 'ZA',
}


def unique_state_code(name, exclude_id=None):
    """A unique short code for a state: the official one if known, else initials."""
    taken = set(State.objects.exclude(id=exclude_id).values_list('code', flat=True))
    official = {k.lower(): v for k, v in NIGERIAN_STATES.items()}
    base = official.get(name.strip().lower()) or official.get('fct (abuja)' if name.strip().lower() in ('fct', 'abuja') else '')
    if not base:
        letters = ''.join(ch for ch in name.upper() if ch.isalpha())
        base = (letters[:2] or 'ST')
    code, n = base, 2
    while code in taken:
        code = f"{base}{n}"
        n += 1
    return code[:10]


class StateSerializer(serializers.ModelSerializer):
    code = serializers.CharField(max_length=10, required=False, allow_blank=True)
    area_count = serializers.SerializerMethodField()

    class Meta:
        model = State
        fields = ['id', 'name', 'code', 'is_active', 'area_count']

    def get_area_count(self, obj):
        return obj.locations.filter(is_active=True).count()

    def validate_name(self, value):
        value = value.strip()
        qs = State.objects.filter(name__iexact=value)
        if self.instance:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError(f'{value} is already in your list.')
        return value

    def validate(self, attrs):
        # The code is unique, so a blank one would collide with the next blank one.
        # Fill it in when creating a state, or when an edit clears it.
        if self.instance is None or 'code' in attrs:
            exclude_id = self.instance.id if self.instance else None
            name = attrs.get('name') or self.instance.name
            code = (attrs.get('code') or '').strip().upper() or unique_state_code(name, exclude_id)
            clash = State.objects.filter(code=code).exclude(id=exclude_id).first()
            if clash:
                raise serializers.ValidationError({'code': f'Code {code} is already used by {clash.name}.'})
            attrs['code'] = code
        return attrs


class LocationSerializer(serializers.ModelSerializer):
    state = StateSerializer(read_only=True)
    state_id = serializers.PrimaryKeyRelatedField(
        queryset=State.objects.all(), source='state', write_only=True
    )

    class Meta:
        model = Location
        fields = ['id', 'state', 'state_id', 'name', 'pickup_point', 'delivery_fee', 'is_active']

    def validate_pickup_point(self, value):
        return value.strip()

    def validate_delivery_fee(self, value):
        if value < 0:
            raise serializers.ValidationError('Delivery fee cannot be negative.')
        return value

    def validate(self, attrs):
        state = attrs.get('state') or (self.instance.state if self.instance else None)
        name = (attrs.get('name') or (self.instance.name if self.instance else '')).strip()
        if 'name' in attrs:
            attrs['name'] = name
        clash = Location.objects.filter(state=state, name__iexact=name)
        if self.instance:
            clash = clash.exclude(id=self.instance.id)
        if state and name and clash.exists():
            raise serializers.ValidationError({'name': f'{name} is already an area in {state.name}.'})
        return attrs


class OrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_image = serializers.ImageField(source='product.image', read_only=True)
    subtotal = serializers.ReadOnlyField()

    class Meta:
        model = OrderItem
        fields = ['id', 'product', 'product_name', 'product_image', 'quantity', 'price', 'subtotal']


def _payment_status(order):
    """'paid', 'review' (bank transfer proof waiting for an admin), 'pending'
    (online attempt started), 'failed', or 'unpaid' (no attempt yet)."""
    payments = list(order.payments.all())
    statuses = {p.status for p in payments}
    if 'successful' in statuses:
        return 'paid'
    if any(p.provider == 'manual' and p.status == 'processing' for p in payments):
        return 'review'
    if statuses & {'pending', 'processing'}:
        return 'pending'
    if statuses:
        return 'failed'
    return 'unpaid'


def _latest_manual(order):
    return next((p for p in order.payments.all() if p.provider == 'manual'), None)  # newest first


def _manual_review_info(order):
    """Where a bank transfer stands, for the customer (no proof file or admin details)."""
    p = _latest_manual(order)
    if not p:
        return None
    return {
        'status': {'processing': 'review', 'successful': 'approved', 'failed': 'rejected'}.get(p.status, p.status),
        'submitted_at': p.created_at,
        'rejection_reason': p.failure_reason if p.status == 'failed' else '',
    }


class OrderSerializer(serializers.ModelSerializer):
    """Full order view for admins and the buyer who owns it."""

    items = OrderItemSerializer(many=True, read_only=True)
    buyer_username = serializers.CharField(source='buyer.username', read_only=True, default=None)
    buyer_email = serializers.CharField(source='buyer.email', read_only=True, default=None)
    delivery_location_name = serializers.CharField(source='delivery_location.name', read_only=True, default=None)
    delivery_location_state = serializers.CharField(source='delivery_location.state.name', read_only=True, default=None)
    is_guest = serializers.BooleanField(read_only=True)
    payment_status = serializers.SerializerMethodField()
    payment = serializers.SerializerMethodField()
    manual_payment = serializers.SerializerMethodField()
    access_token = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'order_id', 'buyer', 'buyer_username', 'buyer_email', 'is_guest',
            'customer_name', 'customer_email', 'customer_phone',
            'status', 'payment_method', 'payment_status', 'payment', 'manual_payment', 'access_token',
            'total_amount', 'shipping_address', 'delivery_location',
            'delivery_location_name', 'delivery_location_state', 'delivery_fee',
            'notes', 'items', 'created_at', 'updated_at'
        ]
        read_only_fields = fields

    def get_payment_status(self, order):
        return _payment_status(order)

    def get_payment(self, order):
        """The successful payment, if any: what the customer paid and the fee on top."""
        paid = next((p for p in order.payments.all() if p.status == 'successful'), None)
        if not paid:
            return None
        return {
            'provider': paid.provider,
            'amount': str(paid.amount),
            'fee': str(paid.fee),
            'reference': paid.tx_ref,
            'method': paid.payment_method,
            'paid_at': paid.paid_at,
        }

    def get_access_token(self, order):
        """Only for the signed-in buyer who placed it: lets their account page link to tracking/payment."""
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user and user.is_authenticated and order.buyer_id == user.id:
            return order.access_token
        return None

    def get_manual_payment(self, order):
        """The latest bank-transfer proof, for the admin to check (and the buyer who sent it)."""
        p = _latest_manual(order)
        if not p:
            return None
        request = self.context.get('request')
        # Receipts are private: this endpoint checks the viewer is an admin (or the buyer).
        url = f"/api/payments/payments/{p.id}/proof/" if p.proof else None
        if url and request:
            url = request.build_absolute_uri(url)
        return {
            'id': p.id,
            'status': p.status,
            'awaiting_review': p.awaiting_review,
            'amount': str(p.amount),
            'proof_url': url,
            'proof_is_pdf': bool(p.proof and p.proof.name.lower().endswith('.pdf')),
            'payer_name': p.payer_name,
            'customer_note': p.customer_note,
            'submitted_at': p.created_at,
            'reviewed_at': p.reviewed_at,
            'reviewed_by': p.reviewed_by.username if p.reviewed_by else None,
            'review_note': p.review_note,
            'uploads': sum(1 for x in order.payments.all() if x.provider == 'manual'),
        }


class OrderTrackingSerializer(serializers.ModelSerializer):
    """What anyone holding the order number + contact (or access token) may see."""

    items = OrderItemSerializer(many=True, read_only=True)
    delivery_location_name = serializers.CharField(source='delivery_location.name', read_only=True, default=None)
    delivery_location_state = serializers.CharField(source='delivery_location.state.name', read_only=True, default=None)
    payment_status = serializers.SerializerMethodField()
    bank_transfer = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id', 'order_id', 'customer_name', 'status', 'payment_method', 'payment_status', 'bank_transfer',
            'total_amount',
            'delivery_fee', 'delivery_location_name', 'delivery_location_state',
            'items', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_payment_status(self, order):
        return _payment_status(order)

    def get_bank_transfer(self, order):
        return _manual_review_info(order)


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
    payment_method = serializers.ChoiceField(choices=['manual', 'paystack'], required=False, allow_blank=True)

    class Meta:
        model = Order
        fields = [
            'items', 'location_id', 'detailed_address', 'notes',
            'customer_name', 'customer_email', 'customer_phone', 'payment_method',
        ]

    def validate_payment_method(self, value):
        from payments.options import manual_enabled, paystack_enabled

        if value == 'paystack' and not paystack_enabled():
            raise serializers.ValidationError('Card payment is coming soon. Please pay by bank transfer.')
        if value == 'manual' and not manual_enabled():
            raise serializers.ValidationError('Bank transfer is not available right now.')
        return value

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
            errors['customer_phone'] = 'Please add a phone number so we can call you when your order arrives.'
        if not signed_in:
            errors['non_field_errors'] = ['Please sign in or create an account to place an order.']
        elif not user.email_verified and not is_site_admin(user):
            errors['non_field_errors'] = ['Please confirm your email address with the code we sent you before ordering.']
        if not email:
            errors['customer_email'] = 'Please add an email for your receipt and payment.'
        if not attrs.get('location_id') and Location.objects.filter(is_active=True, state__is_active=True).exists():
            errors['location_id'] = 'Please choose where you will pick up your order.'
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
                delivery_location = Location.objects.get(id=location_id, is_active=True, state__is_active=True)
                delivery_fee = delivery_location.delivery_fee
            except Location.DoesNotExist:
                raise serializers.ValidationError({'location_id': 'Please choose a valid pickup location.'})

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
            # Snapshot of where to collect, so later edits to the location don't change old orders.
            shipping_address=(delivery_location.pickup_point if delivery_location else '') or detailed_address,
            delivery_location=delivery_location,
            delivery_fee=delivery_fee,
            notes=validated_data.get('notes', ''),
            payment_method=validated_data.get('payment_method') or '',
        )
        OrderItem.objects.bulk_create([
            OrderItem(order=order, product=products[pid], quantity=qty, price=products[pid].price)
            for pid, qty in wanted.items()
        ])

        # Locks the product rows and raises a friendly error if anything sold out meanwhile.
        reserve_stock(order)
        return order
