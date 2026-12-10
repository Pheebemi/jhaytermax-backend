from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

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
