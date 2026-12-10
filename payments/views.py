import hmac
import json

from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response

from accounts.permissions import is_site_admin

from .models import Payment
from .serializers import PaymentInitiateSerializer, PaymentResultSerializer, PaymentSerializer
from .utils import initiate_flutterwave_payment, mark_order_paid, verify_flutterwave_payment


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PaymentSerializer
    pagination_class = None

    def get_permissions(self):
        # Guests pay too, so starting and checking a payment needs no account.
        # Both are guarded by secrets: the order's access token, or the tx_ref.
        if self.action in ('initiate', 'verify'):
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        qs = Payment.objects.select_related('order', 'user')
        if is_site_admin(user):
            return qs.all()
        return qs.filter(user=user)

    @action(detail=False, methods=['post'])
    def initiate(self, request):
        serializer = PaymentInitiateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            payment, payment_link = initiate_flutterwave_payment(
                order=data['order'],
                customer_email=data['customer_email'],
                customer_name=data['customer_name'],
                customer_phone=data.get('customer_phone') or None,
                payment_method=data.get('payment_method') or None,
            )
            return Response({
                'payment_id': payment.id,
                'payment_link': payment_link,
                'tx_ref': payment.tx_ref,
            }, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'])
    def verify(self, request):
        tx_ref = request.data.get('tx_ref')
        if not tx_ref:
            return Response({'error': 'tx_ref is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            payment = verify_flutterwave_payment(tx_ref)
            return Response(PaymentResultSerializer(payment).data)
        except Exception as e:
            error_msg = str(e)
            # If transaction not available yet, return 202 (Accepted) instead of 400
            if "not yet available" in error_msg.lower():
                return Response({
                    'error': error_msg,
                    'status': 'pending',
                    'message': 'Transaction is being processed. Please check again in a moment.'
                }, status=status.HTTP_202_ACCEPTED)
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)


@csrf_exempt
@api_view(['POST'])
@permission_classes([])
def flutterwave_webhook(request):
    """
    Handle Flutterwave webhook notifications
    """
    try:
        # Flutterwave sends the secret hash you set in its dashboard as `verif-hash`.
        # Without a configured secret anyone could forge a "payment successful" event,
        # so webhooks are refused; payments are still confirmed via the callback check.
        signature = request.headers.get('verif-hash', '')
        secret = settings.FLUTTERWAVE_SECRET_HASH
        if not secret or not hmac.compare_digest(signature, secret):
            return Response({'error': 'Invalid signature'}, status=status.HTTP_401_UNAUTHORIZED)

        payload = json.loads(request.body)
        event = payload.get('event')
        data = payload.get('data', {})

        if event == 'charge.completed':
            tx_ref = data.get('tx_ref')
            if tx_ref:
                try:
                    payment = Payment.objects.select_related('order').get(tx_ref=tx_ref)
                    payment.webhook_data = payload

                    if data.get('status') == 'successful':
                        payment.status = 'successful'
                        payment.flw_ref = data.get('flw_ref', '')
                        payment.transaction_id = data.get('id', '')
                        if data.get('created_at'):
                            payment.paid_at = data.get('created_at')
                        if data.get('payment_type'):
                            payment.payment_method = data.get('payment_type', '').lower()
                        payment.save()
                        mark_order_paid(payment)
                    else:
                        payment.status = 'failed'
                        payment.failure_reason = data.get('processor_response', 'Payment failed')
                        payment.save()
                except Payment.DoesNotExist:
                    pass  # Payment not found, ignore

        return Response({'status': 'success'}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
