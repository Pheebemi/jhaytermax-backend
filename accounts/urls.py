from django.urls import path
from rest_framework.throttling import AnonRateThrottle
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .views import (
    MeView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    RegisterView,
    VerifyEmailConfirmView,
    VerifyEmailSendView,
)


class LoginThrottle(AnonRateThrottle):
    """Slow down password guessing: at most 10 sign-in attempts a minute per address."""

    scope = "login"
    rate = "10/min"


class LoginView(TokenObtainPairView):
    throttle_classes = [LoginThrottle]


urlpatterns = [
  path("register/", RegisterView.as_view(), name="register"),
  path("login/", LoginView.as_view(), name="login"),
  path("refresh/", TokenRefreshView.as_view(), name="refresh"),
  path("me/", MeView.as_view(), name="me"),
  path("password-reset/", PasswordResetRequestView.as_view(), name="password-reset"),
  path("password-reset/confirm/", PasswordResetConfirmView.as_view(), name="password-reset-confirm"),
  path("verify-email/send/", VerifyEmailSendView.as_view(), name="verify-email-send"),
  path("verify-email/confirm/", VerifyEmailConfirmView.as_view(), name="verify-email-confirm"),
]
