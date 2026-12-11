from django.contrib.auth import get_user_model
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .serializers import RegisterSerializer, UserSerializer

User = get_user_model()


class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        from .codes import send_code

        send_code(user)
        return Response(UserSerializer(user).data, status=201)


class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(UserSerializer(request.user).data)

# Create your views here.


# --- Password reset -------------------------------------------------------------------

from django.conf import settings  # noqa: E402
from django.contrib.auth.password_validation import validate_password  # noqa: E402
from django.contrib.auth.tokens import default_token_generator  # noqa: E402
from django.core.exceptions import ValidationError as DjangoValidationError  # noqa: E402
from django.utils.encoding import force_bytes, force_str  # noqa: E402
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode  # noqa: E402
from rest_framework import status  # noqa: E402
from rest_framework.throttling import AnonRateThrottle  # noqa: E402


class PasswordResetThrottle(AnonRateThrottle):
    scope = "password_reset"
    rate = "5/hour"


class PasswordResetRequestView(APIView):
    """Email a reset link. Always answers the same way, so it can't reveal who has an account."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetThrottle]

    def post(self, request):
        from orders.notifications import _send

        email = (request.data.get("email") or "").strip()
        if email:
            for user in User.objects.filter(email__iexact=email, is_active=True):
                if not user.has_usable_password():
                    continue
                uid = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                link = f"{settings.FRONTEND_URL}/reset-password?uid={uid}&token={token}"
                _send(
                    "Reset your Jhaytermax password",
                    [user.email],
                    "Reset your password",
                    [
                        "Someone (hopefully you) asked to reset the password for your Jhaytermax account.",
                        "This link works once and expires in 3 days. If you didn't ask for it, you can ignore this email.",
                    ],
                    ("Choose a new password", link),
                    eyebrow="Account security",
                    preheader="Use this link to choose a new password for your Jhaytermax account.",
                )
        return Response({"detail": "If that email has an account, we've sent a link to reset the password."})


class PasswordResetConfirmView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetThrottle]

    def post(self, request):
        bad_link = Response(
            {"detail": "This reset link is invalid or has expired. Please request a new one."},
            status=status.HTTP_400_BAD_REQUEST,
        )
        try:
            uid = force_str(urlsafe_base64_decode(request.data.get("uid") or ""))
            user = User.objects.get(pk=uid, is_active=True)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            return bad_link
        if not default_token_generator.check_token(user, request.data.get("token") or ""):
            return bad_link

        password = request.data.get("password") or ""
        try:
            validate_password(password, user)
        except DjangoValidationError as exc:
            return Response({"password": list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(password)
        user.save(update_fields=["password"])
        return Response({"detail": "Your password has been changed. You can sign in now."})


# --- Email verification ------------------------------------------------------------------

from rest_framework.throttling import UserRateThrottle  # noqa: E402

from .codes import RESEND_SECONDS, check_code, seconds_until_resend, send_code  # noqa: E402


class VerifyEmailThrottle(UserRateThrottle):
    scope = "verify_email"
    rate = "20/hour"


class VerifyEmailSendView(APIView):
    """Email a fresh 6-digit code to the signed-in customer."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VerifyEmailThrottle]

    def post(self, request):
        user = request.user
        if user.email_verified:
            return Response({"detail": "Your email is already confirmed.", "email_verified": True})
        if not user.email:
            return Response({"detail": "Your account has no email address."}, status=status.HTTP_400_BAD_REQUEST)
        wait = seconds_until_resend(user)
        if wait:
            return Response(
                {"detail": f"Please wait {wait} seconds before asking for another code.", "retry_after": wait},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        send_code(user)
        return Response({"detail": f"We've sent a new code to {user.email}.", "retry_after": RESEND_SECONDS})


class VerifyEmailConfirmView(APIView):
    """Check the code the customer typed."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VerifyEmailThrottle]

    def post(self, request):
        if request.user.email_verified:
            return Response(UserSerializer(request.user).data)
        problem = check_code(request.user, request.data.get("code", ""))
        if problem:
            return Response({"code": [problem]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(UserSerializer(request.user).data)
