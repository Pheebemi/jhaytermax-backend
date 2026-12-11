import re
import secrets
from datetime import timedelta

from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from accounts.permissions import IsAdminOrReadOnly, IsSiteAdmin, is_site_admin

from . import notifications
from .models import Location, Order, State
from .serializers import (
    LocationSerializer,
    OrderCreateSerializer,
    OrderSerializer,
    OrderTrackingSerializer,
    StateSerializer,
)
from .stock import release_stock, reserve_stock

LOW_STOCK_THRESHOLD = 10


class TrackingThrottle(AnonRateThrottle):
    """Slow down anyone trying to guess order numbers."""

    scope = 'order_tracking'
    rate = '30/min'


def _digits(phone):
    return re.sub(r'\D', '', phone or '')[-10:]


def _paid_subquery():
    from payments.models import Payment

    return Exists(Payment.objects.filter(order=OuterRef('pk'), status='successful'))


def _review_subquery():
    """Has a bank-transfer proof waiting for an admin to check it."""
    from payments.models import Payment

    return Exists(Payment.objects.filter(order=OuterRef('pk'), provider='manual', status='processing'))


class OrderViewSet(viewsets.ModelViewSet):
    serializer_class = OrderSerializer
    pagination_class = None
    # Orders change only through `update_status`; no free-form edits.
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_permissions(self):
        if self.action in ('create', 'track'):
            return [permissions.AllowAny()]
        if self.action in ('update_status', 'destroy', 'stats', 'partial_update'):
            return [IsSiteAdmin()]
        return [permissions.IsAuthenticated()]

    def get_throttles(self):
        if self.action == 'track':
            return [TrackingThrottle()]
        return super().get_throttles()

    def get_queryset(self):
        qs = Order.objects.select_related(
            'buyer', 'delivery_location', 'delivery_location__state'
        ).prefetch_related('items__product', 'payments', 'payments__reviewed_by')
        user = self.request.user
        if not is_site_admin(user):
            return qs.filter(buyer=user)

        params = self.request.query_params
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('payment') in ('paid', 'unpaid'):
            qs = qs.annotate(_paid=_paid_subquery()).filter(_paid=params['payment'] == 'paid')
        elif params.get('payment') == 'review':
            qs = qs.annotate(_review=_review_subquery()).filter(_review=True)
        if params.get('customer') == 'guest':
            qs = qs.filter(buyer__isnull=True)
        elif params.get('customer') == 'account':
            qs = qs.filter(buyer__isnull=False)
        q = (params.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(order_id__icontains=q)
                | Q(customer_name__icontains=q)
                | Q(customer_email__icontains=q)
                | Q(customer_phone__icontains=q)
                | Q(buyer__username__icontains=q)
                | Q(buyer__email__icontains=q)
            )
        return qs

    def get_serializer_class(self):
        if self.action == 'create':
            return OrderCreateSerializer
        return OrderSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = serializer.save()
        notifications.order_placed(order)
        data = OrderSerializer(order, context={'request': request}).data
        # Returned once, to whoever placed the order: lets a guest pay and track it.
        data['access_token'] = order.access_token
        headers = self.get_success_headers(data)
        return Response(data, status=status.HTTP_201_CREATED, headers=headers)

    def partial_update(self, request, *args, **kwargs):
        return Response({'detail': 'Use update_status to change an order.'}, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def perform_destroy(self, instance):
        release_stock(instance)
        instance.delete()

    @action(detail=True, methods=['patch'])
    def update_status(self, request, pk=None):
        order = self.get_object()
        new_status = request.data.get('status')

        if new_status not in dict(Order.STATUS_CHOICES):
            return Response({'error': 'Invalid status'}, status=status.HTTP_400_BAD_REQUEST)

        if new_status == 'cancelled':
            release_stock(order)
        elif order.status == 'cancelled':
            # Re-opening a cancelled order takes the items out of stock again.
            try:
                reserve_stock(order)
            except serializers.ValidationError as exc:
                return Response({'error': str(exc.detail.get('items', exc.detail))}, status=status.HTTP_400_BAD_REQUEST)

        old_status = order.status
        order.status = new_status
        order.save(update_fields=['status', 'updated_at'])
        notifications.status_changed(order, old_status, new_status)
        return Response(OrderSerializer(order, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def track(self, request):
        """Look up one order without an account.

        Needs the order number plus either the access token from checkout, or the
        email / phone number used when ordering.
        """
        order_ref = (request.query_params.get('order_id') or '').strip().upper()
        token = (request.query_params.get('token') or '').strip()
        contact = (request.query_params.get('contact') or '').strip()
        not_found = Response(
            {'error': "We couldn't find an order with those details. Check the order number and the email or phone you used."},
            status=status.HTTP_404_NOT_FOUND,
        )
        if not order_ref or not (token or contact):
            return not_found

        order = (
            Order.objects.select_related('delivery_location', 'delivery_location__state')
            .prefetch_related('items__product', 'payments', 'payments__reviewed_by')
            .filter(order_id=order_ref)
            .first()
        )
        if not order:
            return not_found

        if token:
            allowed = secrets.compare_digest(token, order.access_token)
        else:
            emails = {e.lower() for e in (order.customer_email, getattr(order.buyer, 'email', '')) if e}
            phone = _digits(order.customer_phone)
            allowed = contact.lower() in emails or (len(_digits(contact)) >= 7 and _digits(contact) == phone)
        if not allowed:
            return not_found

        return Response(OrderTrackingSerializer(order, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def stats(self, request):
        from products.models import Product

        now = timezone.now()
        today = timezone.localdate()
        orders = Order.objects.annotate(_paid=_paid_subquery())
        live = orders.exclude(status='cancelled')

        by_status = {row['status']: row['n'] for row in orders.values('status').annotate(n=Count('id'))}
        paid_live = live.filter(_paid=True)

        start = today - timedelta(days=29)
        daily_rows = (
            orders.filter(created_at__date__gte=start)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(
                orders=Count('id'),
                revenue=Sum('total_amount', filter=Q(_paid=True) & ~Q(status='cancelled')),
            )
        )
        daily_map = {r['day']: r for r in daily_rows}
        daily = []
        for i in range(30):
            day = start + timedelta(days=i)
            row = daily_map.get(day, {})
            daily.append({
                'date': day.isoformat(),
                'orders': row.get('orders', 0),
                'revenue': float(row.get('revenue') or 0),
            })

        low_stock = Product.objects.select_related('category').filter(quantity__lte=LOW_STOCK_THRESHOLD).order_by('quantity')[:8]

        return Response({
            'generated_at': now.isoformat(),
            'revenue_total': float(paid_live.aggregate(s=Sum('total_amount'))['s'] or 0),
            'revenue_30d': float(paid_live.filter(created_at__date__gte=start).aggregate(s=Sum('total_amount'))['s'] or 0),
            'orders_total': orders.count(),
            'orders_today': orders.filter(created_at__date=today).count(),
            'awaiting_payment': live.filter(_paid=False, status='pending').count(),
            'payments_to_review': live.annotate(_review=_review_subquery()).filter(_review=True).count(),
            'to_fulfil': live.filter(status__in=['confirmed', 'processing']).count(),
            'out_for_delivery': by_status.get('shipped', 0),
            'by_status': {key: by_status.get(key, 0) for key, _ in Order.STATUS_CHOICES},
            'guest_orders': orders.filter(buyer__isnull=True).count(),
            'account_orders': orders.filter(buyer__isnull=False).count(),
            'products_total': Product.objects.count(),
            'low_stock_threshold': LOW_STOCK_THRESHOLD,
            'low_stock': [
                {
                    'id': p.id,
                    'name': p.name,
                    'quantity': p.quantity,
                    'category': p.category.name if p.category else None,
                }
                for p in low_stock
            ],
            'daily': daily,
        })


def admin_sees_everything(view):
    """Should this request see switched-off / empty states and areas?

    Admins always can when working on one item (view, edit, switch on/off,
    delete), otherwise an area switched off could never be switched back on.
    For lists they opt in with ?all=1, so an admin browsing checkout sees what
    shoppers see.
    """
    if not is_site_admin(view.request.user):
        return False
    return view.action != 'list' or bool(view.request.query_params.get('all'))


class StateViewSet(viewsets.ModelViewSet):
    serializer_class = StateSerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None

    def get_permissions(self):
        if self.action == 'add_nigeria':
            return [IsSiteAdmin()]
        return super().get_permissions()

    def get_queryset(self):
        qs = State.objects.all()
        if admin_sees_everything(self):
            return qs
        # Shoppers only see states they can actually choose an area in.
        return qs.filter(is_active=True, locations__is_active=True).distinct()

    @action(detail=False, methods=['post'])
    def add_nigeria(self, request):
        """Add any of Nigeria's 36 states + FCT that aren't in the list yet.

        They're added switched on but with no areas, so they only appear at
        checkout once the admin adds an area and fee.
        """
        from .serializers import NIGERIAN_STATES, unique_state_code

        existing = {name.lower() for name in State.objects.values_list('name', flat=True)}
        added = []
        for name in sorted(NIGERIAN_STATES):
            if name.lower() in existing or (name == 'FCT (Abuja)' and existing & {'fct', 'abuja'}):
                continue
            added.append(State.objects.create(name=name, code=unique_state_code(name), is_active=True))
        data = StateSerializer(State.objects.all(), many=True).data
        return Response({'added': len(added), 'states': data})

    def perform_destroy(self, instance):
        if Order.objects.filter(delivery_location__state=instance).exists():
            raise serializers.ValidationError(
                {'error': 'This state has orders, so it can’t be deleted. Switch it off instead.'}
            )
        instance.delete()


class LocationViewSet(viewsets.ModelViewSet):
    serializer_class = LocationSerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None

    def get_queryset(self):
        qs = Location.objects.select_related('state')
        if not admin_sees_everything(self):
            qs = qs.filter(is_active=True, state__is_active=True)
        state_id = self.request.query_params.get('state_id')
        if state_id:
            qs = qs.filter(state_id=state_id)
        return qs.order_by('state__name', 'name')

    def perform_destroy(self, instance):
        if instance.orders.exists():
            raise serializers.ValidationError(
                {'error': 'This area has orders, so it can’t be deleted. Switch it off instead.'}
            )
        instance.delete()
