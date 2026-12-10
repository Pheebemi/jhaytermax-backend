from django.urls import path
from rest_framework.throttling import AnonRateThrottle
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .views import MeView, RegisterView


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
]
