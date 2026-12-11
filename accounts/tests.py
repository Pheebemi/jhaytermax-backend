from django.contrib.auth import get_user_model
from django.core.cache import cache
import re
from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import EmailCode
from products.models import Product

User = get_user_model()


class LoginTests(APITestCase):
    def setUp(self):
        cache.clear()  # throttle counters live in the cache
        User.objects.create_user("boss", "boss@example.com", "pass12345", role="admin")

    def test_admin_can_sign_in_and_is_reported_as_admin(self):
        res = self.client.post("/api/auth/login/", {"username": "boss", "password": "pass12345"}, format="json")
        self.assertEqual(res.status_code, 200)
        me = self.client.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
        self.assertEqual(me.data["role"], "admin")

    def test_repeated_wrong_passwords_are_throttled(self):
        codes = [
            self.client.post("/api/auth/login/", {"username": "boss", "password": "wrong"}, format="json").status_code
            for _ in range(11)
        ]
        self.assertEqual(codes[:10], [401] * 10)
        self.assertEqual(codes[10], 429)


class EmailVerificationTests(APITestCase):
    def setUp(self):
        cache.clear()

    def sign_up(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/api/auth/register/", {
                "username": "ada@example.com", "email": "ada@example.com", "password": "long-pass-123", "name": "Ada Obi",
            }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(res.data["email_verified"])
        user = get_user_model().objects.get(username="ada@example.com")
        self.client.force_authenticate(user)
        return user

    def code_from_email(self):
        message = mail.outbox[-1]
        self.assertEqual(message.alternatives[0][1], "text/html")
        return re.search(r"Your code: (\d{6})", message.body).group(1)

    def order(self):
        product = Product.objects.create(name="Garri", price=Decimal("3000"), quantity=5)
        return self.client.post("/api/orders/orders/", {
            "items": [{"product_id": product.id, "quantity": 1}], "customer_phone": "08031112222",
        }, format="json")

    def test_sign_up_emails_a_code_and_the_right_code_verifies(self):
        user = self.sign_up()
        self.assertEqual(user.first_name, "Ada")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Jhaytermax code", mail.outbox[0].subject)
        code = self.code_from_email()
        self.assertFalse(EmailCode.objects.filter(code_hash=code).exists())  # only a hash is stored

        self.assertEqual(self.order().status_code, 400)  # can't order before confirming
        res = self.client.post("/api/auth/verify-email/confirm/", {"code": code}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["email_verified"])
        self.assertEqual(self.order().status_code, 201)

    def test_wrong_codes_are_limited(self):
        self.sign_up()
        code = self.code_from_email()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            res = self.client.post("/api/auth/verify-email/confirm/", {"code": wrong}, format="json")
            self.assertEqual(res.status_code, 400)
        # Even the right code is refused after 5 misses.
        res = self.client.post("/api/auth/verify-email/confirm/", {"code": code}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("new code", str(res.data))

    def test_expired_code_is_refused_and_resend_waits_a_minute(self):
        self.sign_up()
        code = self.code_from_email()
        res = self.client.post("/api/auth/verify-email/send/")
        self.assertEqual(res.status_code, 429)  # just sent one
        EmailCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1),
                                 created_at=timezone.now() - timedelta(minutes=2))
        res = self.client.post("/api/auth/verify-email/confirm/", {"code": code}, format="json")
        self.assertIn("expired", str(res.data))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post("/api/auth/verify-email/send/").status_code, 200)
        res = self.client.post("/api/auth/verify-email/confirm/", {"code": self.code_from_email()}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
