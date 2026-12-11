from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import BankAccountViewSet, PaymentViewSet, flutterwave_webhook, paystack_webhook

router = DefaultRouter()
router.register(r'payments', PaymentViewSet, basename='payment')
router.register(r'bank-accounts', BankAccountViewSet, basename='bank-account')

urlpatterns = [
    path('', include(router.urls)),
    path('webhook/', flutterwave_webhook, name='flutterwave-webhook'),
    path('paystack/webhook/', paystack_webhook, name='paystack-webhook'),
]


