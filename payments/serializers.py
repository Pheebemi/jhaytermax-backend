import secrets

from rest_framework import serializers

from accounts.permissions import is_site_admin

from .models import BankAccount, Payment


class PaymentSerializer(serializers.ModelSerializer):
    order_id = serializers.CharField(source='order.order_id', read_only=True)
    user_username = serializers.CharField(source='user.username', read_only=True, default=None)

    class Meta:
        model = Payment
        fields = [
            'id', 'provider', 'order', 'order_id', 'user', 'user_username',
            'amount', 'fee', 'currency', 'status', 'payment_method',
            'tx_ref', 'flw_ref', 'transaction_id',
            'customer_email', 'customer_name', 'customer_phone',
            'metadata', 'failure_reason', 'created_at', 'updated_at', 'paid_at'
        ]
        read_only_fields = ['tx_ref', 'flw_ref', 'transaction_id', 'status', 'created_at', 'updated_at', 'paid_at']


class PaymentResultSerializer(serializers.ModelSerializer):
    """What the payment callback page needs; safe to show to whoever holds the tx_ref."""

    order_id = serializers.CharField(source='order.order_id', read_only=True)

    class Meta:
        model = Payment
        fields = ['id', 'provider', 'order', 'order_id', 'amount', 'fee', 'currency', 'status', 'failure_reason', 'paid_at']
        read_only_fields = fields


def payable_order(order_id, token, request):
    """The order, if this request may pay for it and it still needs paying.

    Allowed: the signed-in buyer who placed it, an admin, or whoever holds the
    order's access token (guests get it at checkout).
    """
    from orders.models import Order

    try:
        order = Order.objects.select_related('buyer').get(id=order_id)
    except (Order.DoesNotExist, ValueError, TypeError):
        raise serializers.ValidationError({'order_id': 'Order not found.'})

    user = request.user
    allowed = (
        (user.is_authenticated and order.buyer_id == user.id)
        or is_site_admin(user)
        or (token and secrets.compare_digest(token, order.access_token))
    )
    if not allowed:
        raise serializers.ValidationError({'order_id': "You don't have permission to pay for this order."})
    if order.status == 'cancelled':
        raise serializers.ValidationError({'order_id': 'This order was cancelled.'})
    if order.is_paid:
        raise serializers.ValidationError({'order_id': 'This order has already been paid for.'})
    return order


class BankAccountSerializer(serializers.ModelSerializer):
    # Accept "0123 456 789" or "0123-456-789"; validate_account_number keeps the 10 digits.
    account_number = serializers.CharField(max_length=20)

    class Meta:
        model = BankAccount
        fields = ['id', 'bank_name', 'account_name', 'account_number', 'is_active']

    def validate_account_number(self, value):
        digits = ''.join(ch for ch in value if ch.isdigit())
        if len(digits) != 10:
            raise serializers.ValidationError('Nigerian account numbers (NUBAN) are 10 digits.')
        return digits

    def validate(self, attrs):
        for field in ('bank_name', 'account_name'):
            if field in attrs:
                attrs[field] = attrs[field].strip()
        return attrs


class ManualPaymentSerializer(serializers.Serializer):
    order_id = serializers.IntegerField()
    access_token = serializers.CharField(required=False, allow_blank=True)
    proof = serializers.FileField()
    payer_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True)

    def validate(self, attrs):
        attrs['order'] = payable_order(attrs['order_id'], attrs.get('access_token') or '', self.context['request'])
        return attrs


class PaymentReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=['approve', 'reject'])
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs['decision'] == 'reject' and not (attrs.get('note') or '').strip():
            raise serializers.ValidationError({'note': 'Tell the customer why, so they can fix it.'})
        return attrs


class PaymentInitiateSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(required=True)
    access_token = serializers.CharField(required=False, allow_blank=True)
    customer_email = serializers.EmailField(required=False, allow_blank=True)
    customer_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    customer_phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    payment_method = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)

    def validate(self, attrs):
        order = payable_order(attrs['order_id'], attrs.get('access_token') or '', self.context['request'])
        attrs['order'] = order
        attrs['customer_email'] = attrs.get('customer_email') or order.customer_email or getattr(order.buyer, 'email', '')
        attrs['customer_name'] = attrs.get('customer_name') or order.customer_name or getattr(order.buyer, 'username', '')
        attrs['customer_phone'] = attrs.get('customer_phone') or order.customer_phone
        if not attrs['customer_email']:
            raise serializers.ValidationError({'customer_email': 'An email is needed to pay online.'})
        return attrs
