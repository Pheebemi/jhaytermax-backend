"""Emails, auto-cancel, backups, password reset and private receipts."""
import io
import shutil
import tempfile
import zipfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from orders.models import Order
from orders.testing import post_order
from payments.models import BankAccount, Payment
from products.models import Product

User = get_user_model()
TMP = tempfile.mkdtemp()
FILES = dict(
    MEDIA_ROOT=f"{TMP}/media",
    PRIVATE_MEDIA_ROOT=f"{TMP}/private",
    BACKUP_DIR=f"{TMP}/backups",
    FRONTEND_URL="https://shop.example.com",
    STORE_NOTIFY_EMAILS=["orders@example.com"],
    PAYSTACK_SECRET_KEY="",
)


def png():
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), (250, 250, 250)).save(buf, format="PNG")
    return SimpleUploadedFile("r.png", buf.getvalue(), content_type="image/png")


@override_settings(**FILES)
class OperationsTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_user("boss", "boss@example.com", "pass12345", role="admin")
        self.product = Product.objects.create(name="Garri", price=Decimal("5000"), quantity=10)
        BankAccount.objects.create(bank_name="First Bank", account_name="Jhaytermax Limited", account_number="2049221246")

    def order(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            res = post_order(self.client, {
                "items": [{"product_id": self.product.id, "quantity": 2}], "payment_method": "manual",
                "customer_name": "Bola", "customer_email": "bola@example.com", "customer_phone": "08031112222", **extra,
            })
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def upload(self, order):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/api/payments/payments/manual/", {
                "order_id": order["id"], "access_token": order["access_token"], "proof": png(),
            }, format="multipart")

    # --- emails ---

    def test_order_emails_customer_and_shop(self):
        o = self.order()
        to = {m.to[0]: m for m in mail.outbox}
        self.assertIn("bola@example.com", to)
        self.assertIn("orders@example.com", to)
        customer = to["bola@example.com"]
        self.assertIn(o["order_id"], customer.subject)
        self.assertIn("2049221246", customer.body)  # bank details to pay into
        self.assertIn("https://shop.example.com/payment/manual?", customer.body)
        self.assertEqual(customer.alternatives[0][1], "text/html")

    def test_receipt_approve_reject_and_status_emails(self):
        o = self.order()
        mail.outbox.clear()
        payment_id = self.upload(o).data["id"]
        self.assertEqual({m.to[0] for m in mail.outbox}, {"bola@example.com", "orders@example.com"})

        self.client.force_authenticate(self.admin)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/api/payments/payments/{payment_id}/review/", {"decision": "reject", "note": "Wrong amount"}, format="json")
        self.assertIn("Wrong amount", mail.outbox[0].body)

        self.client.force_authenticate(None)
        new_id = self.upload(o).data["id"]
        self.client.force_authenticate(self.admin)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/api/payments/payments/{new_id}/review/", {"decision": "approve"}, format="json")
        self.assertIn("Payment confirmed", mail.outbox[0].subject)

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f"/api/orders/orders/{o['id']}/update_status/", {"status": "shipped"}, format="json")
        self.assertIn("on its way", mail.outbox[0].subject)

    @override_settings(EMAIL_BACKEND="orders.tests_operations.BrokenBackend")
    def test_mail_server_failure_does_not_break_checkout(self):
        self.order()  # would raise if email errors leaked out
        self.assertEqual(Order.objects.count(), 1)

    # --- auto-cancel ---

    def test_unpaid_orders_are_cancelled_and_stock_returned(self):
        old = self.order()
        waiting = self.order()
        self.upload(waiting)  # receipt in review: must be left alone
        fresh = self.order()
        Order.objects.filter(id__in=[old["id"], waiting["id"]]).update(created_at=timezone.now() - timedelta(hours=72))
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, 4)

        out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("cancel_unpaid_orders", stdout=out)
        self.assertIn("Cancelled 1", out.getvalue())
        self.assertEqual(Order.objects.get(id=old["id"]).status, "cancelled")
        self.assertEqual(Order.objects.get(id=waiting["id"]).status, "pending")
        self.assertEqual(Order.objects.get(id=fresh["id"]).status, "pending")
        self.product.refresh_from_db()
        self.assertEqual(self.product.quantity, 6)
        self.assertTrue(any("cancelled" in m.subject for m in mail.outbox))

    # --- backups ---

    def test_backup_contains_data_and_files_and_rotates(self):
        o = self.order()
        self.upload(o)
        for _ in range(3):
            call_command("backup_store", keep=2, stdout=io.StringIO())
        backups = sorted(Path(FILES["BACKUP_DIR"]).glob("*.zip"))
        self.assertLessEqual(len(backups), 2)
        with zipfile.ZipFile(backups[-1]) as zf:
            names = zf.namelist()
            self.assertIn("data.json", names)
            self.assertIn(o["order_id"], zf.read("data.json").decode())
            self.assertTrue(any(n.startswith("private_media/payment_proofs/") for n in names))

    # --- password reset ---

    def test_password_reset_flow(self):
        user = User.objects.create_user("ada@example.com", "ada@example.com", "old-pass-123")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/api/auth/password-reset/", {"email": "ADA@example.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        link = next(line for line in mail.outbox[0].body.splitlines() if "reset-password?" in line)
        query = dict(part.split("=", 1) for part in link.split("?", 1)[1].split("&"))

        weak = self.client.post("/api/auth/password-reset/confirm/", {**query, "password": "123"}, format="json")
        self.assertEqual(weak.status_code, 400)
        ok = self.client.post("/api/auth/password-reset/confirm/", {**query, "password": "Fresh-Harvest-2026"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.data)
        user.refresh_from_db()
        self.assertTrue(user.check_password("Fresh-Harvest-2026"))
        # link is single-use
        again = self.client.post("/api/auth/password-reset/confirm/", {**query, "password": "Another-Pass-2026"}, format="json")
        self.assertEqual(again.status_code, 400)

    def test_password_reset_does_not_reveal_accounts(self):
        res = self.client.post("/api/auth/password-reset/", {"email": "nobody@example.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    # --- private receipts ---

    def test_receipts_are_private(self):
        o = self.order()
        payment_id = self.upload(o).data["id"]
        payment = Payment.objects.get(id=payment_id)
        self.assertTrue(Path(FILES["PRIVATE_MEDIA_ROOT"], payment.proof.name).exists())
        self.assertFalse(Path(FILES["MEDIA_ROOT"], payment.proof.name).exists())

        url = f"/api/payments/payments/{payment_id}/proof/"
        self.assertIn(self.client.get(url).status_code, (401, 403))
        self.client.force_authenticate(User.objects.create_user("eve", "eve@example.com", "pass12345"))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_authenticate(self.admin)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "image/jpeg")
        detail = self.client.get(f"/api/orders/orders/{o['id']}/").data
        self.assertTrue(detail["manual_payment"]["proof_url"].endswith(url))


class BrokenBackend:
    def __init__(self, *args, **kwargs):
        pass

    def send_messages(self, messages):
        raise ConnectionError("SMTP down")

    def open(self):
        pass

    def close(self):
        pass
