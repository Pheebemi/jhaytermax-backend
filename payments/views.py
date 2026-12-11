import hmac
import json
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.http import FileResponse, Http404
from django.views.decorators.csrf import csrf_exempt
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response

from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.throttling import AnonRateThrottle

from accounts.permissions import IsAdminOrReadOnly, IsSiteAdmin, is_site_admin

from orders import notifications

from . import paystack
from .manual import ProofProblem, review_manual_payment, submit_manual_payment
from .models import BankAccount, Payment
from .options import manual_enabled, payment_options
from .serializers import (
    BankAccountSerializer,
    ManualPaymentSerializer,
    PaymentInitiateSerializer,
    PaymentResultSerializer,
    PaymentReviewSerializer,
    PaymentSerializer,
)
from .utils import initiate_flutterwave_payment, mark_order_paid, verify_flutterwave_payment


class ProofUploadThrottle(AnonRateThrottle):
    scope = 'proof_upload'
    rate = '20/hour'


class BankAccountViewSet(viewsets.ModelViewSet):
    """Accounts customers can transfer to. Public list = active ones; admins manage all."""

    serializer_class = BankAccountSerializer
    permission_classes = [IsAdminOrReadOnly]
    pagination_class = None

    def get_queryset(self):
        qs = BankAccount.objects.all()
        if is_site_admin(self.request.user) and (self.action != 'list' or self.request.query_params.get('all')):
            return qs
        return qs.filter(is_active=True)


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PaymentSerializer
    pagination_class = None

    def get_permissions(self):
        # Guests pay too, so starting and checking a payment needs no account.
        # Both are guarded by secrets: the order's access token, or the reference.
        if self.action in ('initiate', 'verify', 'fee_quote', 'options', 'manual'):
            return [permissions.AllowAny()]
        if self.action == 'review':
            return [IsSiteAdmin()]
        return [permissions.IsAuthenticated()]

    def get_throttles(self):
        if self.action == 'manual':
            return [ProofUploadThrottle()]
        return super().get_throttles()

    @action(detail=False, methods=['get'])
    def options(self, request):
        """Payment methods available at checkout, plus the bank accounts for transfers."""
        data = payment_options()
        accounts = BankAccount.objects.filter(is_active=True)
        data['manual']['accounts'] = BankAccountSerializer(accounts, many=True).data
        return Response(data)

    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser, FormParser])
    def manual(self, request):
        """Customer uploads proof of a bank transfer; it waits for an admin to check it."""
        if not manual_enabled():
            return Response({'error': 'Bank transfer is not available right now.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = ManualPaymentSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            payment = submit_manual_payment(
                data['order'], data['proof'], (data.get('payer_name') or '').strip(), (data.get('note') or '').strip()
            )
        except ProofProblem as exc:
            return Response({'proof': [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        notifications.receipt_received(payment)
        order = data['order']
        if not order.payment_method:
            order.payment_method = 'manual'
            order.save(update_fields=['payment_method', 'updated_at'])
        return Response(PaymentResultSerializer(payment).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def proof(self, request, pk=None):
        """The uploaded receipt, for admins (and the signed-in buyer who sent it)."""
        payment = self.get_object()  # queryset already limits buyers to their own payments
        if not payment.proof:
            raise Http404("No receipt uploaded")
        name = payment.proof.name.lower()
        content_type = 'application/pdf' if name.endswith('.pdf') else 'image/jpeg'
        response = FileResponse(payment.proof.open('rb'), content_type=content_type)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['post'])
    def review(self, request, pk=None):
        """Admin approves (order confirmed) or rejects (customer can re-upload) a transfer."""
        payment = self.get_object()
        serializer = PaymentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            review_manual_payment(
                payment,
                approve=serializer.validated_data['decision'] == 'approve',
                admin=request.user,
                note=(serializer.validated_data.get('note') or '').strip(),
            )
        except ProofProblem as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        from orders.serializers import OrderSerializer

        order = payment.order.__class__.objects.prefetch_related('items__product', 'payments').get(pk=payment.order_id)
        return Response(OrderSerializer(order, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def fee_quote(self, request):
        """The payment fee a customer would pay on `amount` (shown at checkout)."""
        try:
            amount = Decimal(request.query_params.get('amount', ''))
        except (InvalidOperation, TypeError):
            return Response({'error': 'amount is required'}, status=status.HTTP_400_BAD_REQUEST)
        if amount < 0 or amount > Decimal('100000000'):
            return Response({'error': 'amount is out of range'}, status=status.HTTP_400_BAD_REQUEST)
        if settings.PAYMENT_PROVIDER != 'paystack':
            return Response({'provider': settings.PAYMENT_PROVIDER, 'passes_fee_to_customer': False,
                             'amount': float(amount), 'fee': 0.0, 'total': float(amount)})
        return Response(paystack.fee_quote(amount))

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
            if settings.PAYMENT_PROVIDER == 'paystack':
                payment, payment_link = paystack.initiate_paystack_payment(
                    order=data['order'],
                    customer_email=data['customer_email'],
                    customer_name=data['customer_name'],
                    customer_phone=data.get('customer_phone') or None,
                )
            else:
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
                'provider': payment.provider,
                'amount': str(payment.amount),
                'fee': str(payment.fee),
            }, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'])
    def verify(self, request):
        # Paystack returns ?reference=...; Flutterwave returns ?tx_ref=...
        tx_ref = request.data.get('tx_ref') or request.data.get('reference')
        if not tx_ref:
            return Response({'error': 'tx_ref is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            known = Payment.objects.filter(tx_ref=tx_ref).values_list('provider', flat=True).first()
            if known == 'paystack':
                payment = paystack.verify_paystack_payment(tx_ref)
            else:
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


@csrf_exempt
@api_view(['POST'])
@permission_classes([])
def paystack_webhook(request):
    """Paystack calls this when a charge succeeds.

    The signature proves the call came from Paystack. Even so, we re-check the
    transaction with Paystack's API (amount and currency included) rather than
    trusting the body.
    """
    if not paystack.valid_webhook_signature(request.body, request.headers.get('x-paystack-signature', '')):
        return Response({'error': 'Invalid signature'}, status=status.HTTP_401_UNAUTHORIZED)
    try:
        payload = json.loads(request.body)
    except ValueError:
        return Response({'error': 'Bad payload'}, status=status.HTTP_400_BAD_REQUEST)

    if payload.get('event') == 'charge.success':
        reference = (payload.get('data') or {}).get('reference')
        if reference and Payment.objects.filter(tx_ref=reference, provider='paystack').exists():
            try:
                paystack.verify_paystack_payment(reference)
            except paystack.PaymentError:
                pass  # Paystack retries webhooks; the callback check also confirms.
    # Always 200 so Paystack doesn't keep retrying events we don't handle.
    return Response({'status': 'ok'})
