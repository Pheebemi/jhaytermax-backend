import hashlib
import hmac
import json
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from orders.models import Order
from payments.models import Payment
from payments.paystack import customer_fee, paystack_charge
from products.models import Product

SECRET = "sk_test_unit"
PAYSTACK = dict(
    PAYMENT_PROVIDER="paystack",
    PAYSTACK_SECRET_KEY=SECRET,
    PAYSTACK_PASS_FEES_TO_CUSTOMER=True,
    PAYSTACK_FEE_PERCENT="1.5",
    PAYSTACK_FEE_FLAT="100",
    PAYSTACK_FEE_FLAT_WAIVED_UNDER="2500",
    PAYSTACK_FEE_CAP="2000",
)


@override_settings(**PAYSTACK)
class FeeTests(SimpleTestCase):
    """The customer pays the fee, and the store nets at least the order total."""

    def test_store_receives_full_order_total(self):
        for amount in ("500", "2400", "2420", "2500", "5000", "13800", "100000", "126000", "133000", "500000", "2000000"):
            total = Decimal(amount)
            fee = customer_fee(total)
            charged = total + fee
            net = charged - paystack_charge(charged)
            self.assertGreaterEqual(net, total, amount)
            self.assertLess(net - total, Decimal("2"), f"overcharged on {amount}")  # never more than ~1 naira extra
            self.assertEqual(fee, fee.to_integral_value(), "fee is whole naira")

    def test_known_values(self):
        self.assertEqual(customer_fee(Decimal("13800")), Decimal("312"))  # 14,112 charged; Paystack takes 311.68
        self.assertEqual(customer_fee(Decimal("1000")), Decimal("16"))  # under NGN 2,500: no flat fee
        self.assertEqual(customer_fee(Decimal("500000")), Decimal("2000"))  # capped

    @override_settings(PAYSTACK_PASS_FEES_TO_CUSTOMER=False)
    def test_store_can_absorb_fees_instead(self):
        self.assertEqual(customer_fee(Decimal("13800")), Decimal("0"))


def fake_response(payload):
    resp = mock.Mock()
    resp.json.return_value = payload
    return resp


@override_settings(**PAYSTACK)
class PaystackFlowTests(APITestCase):
    def setUp(self):
        product = Product.objects.create(name="Ofada rice", price=Decimal("13800"), quantity=10)
        res = self.client.post("/api/orders/orders/", {
            "items": [{"product_id": product.id, "quantity": 1}],
            "customer_name": "Bola Guest", "customer_email": "bola@example.com", "customer_phone": "08031112222",
        }, format="json")
        self.order = res.data

    def start_payment(self):
        init = fake_response({"status": True, "data": {"authorization_url": "https://checkout.paystack.com/abc", "access_code": "abc", "reference": "x"}})
        with mock.patch("payments.paystack.requests.post", return_value=init) as post:
            res = self.client.post("/api/payments/payments/initiate/", {
                "order_id": self.order["id"], "access_token": self.order["access_token"],
            }, format="json")
        return res, post

    def verify_with(self, reference, **tx):
        data = {"status": "success", "amount": 1411200, "currency": "NGN", "id": 42, "channel": "card",
                "paid_at": "2026-12-11T10:00:00.000Z", **tx}
        with mock.patch("payments.paystack.requests.get", return_value=fake_response({"status": True, "data": data})):
            return self.client.post("/api/payments/payments/verify/", {"reference": reference}, format="json")

    def test_fee_quote(self):
        res = self.client.get("/api/payments/payments/fee_quote/", {"amount": "13800"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual((res.data["fee"], res.data["total"]), (312.0, 14112.0))
        self.assertTrue(res.data["passes_fee_to_customer"])

    def test_initiate_charges_order_total_plus_fee(self):
        res, post = self.start_payment()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["payment_link"], "https://checkout.paystack.com/abc")
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["amount"], 1411200)  # kobo: 13,800 + 312 fee
        self.assertEqual(sent["email"], "bola@example.com")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], f"Bearer {SECRET}")
        payment = Payment.objects.get()
        self.assertEqual((payment.provider, payment.amount, payment.fee), ("paystack", Decimal("14112"), Decimal("312")))

    def test_successful_payment_confirms_order(self):
        res, _ = self.start_payment()
        verify = self.verify_with(res.data["tx_ref"])
        self.assertEqual(verify.data["status"], "successful")
        self.assertEqual(Order.objects.get(id=self.order["id"]).status, "confirmed")

    def test_wrong_amount_is_not_accepted(self):
        res, _ = self.start_payment()
        verify = self.verify_with(res.data["tx_ref"], amount=100)  # someone paid ₦1
        self.assertEqual(verify.data["status"], "failed")
        self.assertEqual(Order.objects.get(id=self.order["id"]).status, "pending")

    def test_abandoned_payment_leaves_order_unpaid(self):
        res, _ = self.start_payment()
        verify = self.verify_with(res.data["tx_ref"], status="abandoned")
        self.assertEqual(verify.data["status"], "cancelled")
        self.assertEqual(Order.objects.get(id=self.order["id"]).status, "pending")

    def test_paid_order_cannot_be_paid_twice(self):
        res, _ = self.start_payment()
        self.verify_with(res.data["tx_ref"])
        again, _ = self.start_payment()
        self.assertEqual(again.status_code, 400)

    def test_admin_order_view_shows_fee(self):
        from django.contrib.auth import get_user_model

        res, _ = self.start_payment()
        self.verify_with(res.data["tx_ref"])
        admin = get_user_model().objects.create_user("boss", "b@example.com", "pass12345", role="admin")
        self.client.force_authenticate(admin)
        order = self.client.get(f"/api/orders/orders/{self.order['id']}/").data
        self.assertEqual(order["payment"]["fee"], "312.00")
        self.assertEqual(order["payment"]["amount"], "14112.00")
        self.assertEqual(order["total_amount"], "13800.00")  # store's revenue excludes the fee

    def webhook(self, body, signature=None):
        raw = json.dumps(body).encode()
        sig = signature or hmac.new(SECRET.encode(), raw, hashlib.sha512).hexdigest()
        return self.client.generic("POST", "/api/payments/paystack/webhook/", raw,
                                   content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig)

    def test_signed_webhook_confirms_after_rechecking_with_paystack(self):
        res, _ = self.start_payment()
        ref = res.data["tx_ref"]
        tx = {"status": "success", "amount": 1411200, "currency": "NGN", "id": 7, "channel": "bank_transfer"}
        with mock.patch("payments.paystack.requests.get", return_value=fake_response({"status": True, "data": tx})) as get:
            self.assertEqual(self.webhook({"event": "charge.success", "data": {"reference": ref}}).status_code, 200)
        get.assert_called_once()
        self.assertEqual(Order.objects.get(id=self.order["id"]).status, "confirmed")

    def test_forged_webhook_is_refused(self):
        res, _ = self.start_payment()
        forged = self.webhook({"event": "charge.success", "data": {"reference": res.data["tx_ref"]}}, signature="nope")
        self.assertEqual(forged.status_code, 401)
        self.assertEqual(Order.objects.get(id=self.order["id"]).status, "pending")

    @override_settings(PAYSTACK_SECRET_KEY="")
    def test_missing_keys_give_a_clear_message(self):
        res, _ = self.start_payment()
        self.assertEqual(res.status_code, 400)
        self.assertIn("isn't set up", res.data["error"])


# --- Manual bank transfer -----------------------------------------------------

import io as _io  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402

from django.contrib.auth import get_user_model  # noqa: E402
from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from PIL import Image  # noqa: E402

from payments.models import BankAccount  # noqa: E402

PROOF_MEDIA = tempfile.mkdtemp()


def screenshot(name="receipt.png", size=(900, 1600)):
    buf = _io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@override_settings(MEDIA_ROOT=PROOF_MEDIA, PRIVATE_MEDIA_ROOT=PROOF_MEDIA, PAYMENT_PROVIDER="paystack", PAYSTACK_SECRET_KEY="")
class ManualTransferTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(PROOF_MEDIA, ignore_errors=True)

    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user("boss", "boss@example.com", "pass12345", role="admin")
        self.buyer = User.objects.create_user("ada", "ada@example.com", "pass12345")
        self.product = Product.objects.create(name="Garri", price=Decimal("5000"), quantity=10)

    def add_account(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post("/api/payments/bank-accounts/", {
            "bank_name": "GTBank", "account_name": "Jhaytermax Limited", "account_number": "0123 456 789",
        }, format="json")
        self.client.force_authenticate(None)
        return res

    def place_order(self, method="manual"):
        res = self.client.post("/api/orders/orders/", {
            "items": [{"product_id": self.product.id, "quantity": 2}], "payment_method": method,
            "customer_name": "Bola", "customer_email": "bola@example.com", "customer_phone": "08031112222",
        }, format="json")
        return res

    def upload(self, order, file=None, token=None, **extra):
        data = {"order_id": order["id"], "access_token": order["access_token"] if token is None else token,
                "proof": file or screenshot(), **extra}
        return self.client.post("/api/payments/payments/manual/", data, format="multipart")

    def review(self, payment_id, decision, note=""):
        self.client.force_authenticate(self.admin)
        res = self.client.post(f"/api/payments/payments/{payment_id}/review/", {"decision": decision, "note": note}, format="json")
        self.client.force_authenticate(None)
        return res

    def track(self, order):
        return self.client.get("/api/orders/orders/track/", {"order_id": order["order_id"], "token": order["access_token"]}).data

    # -- setup & options --

    def test_options_before_and_after_bank_account(self):
        opts = self.client.get("/api/payments/payments/options/").data
        self.assertFalse(opts["manual"]["enabled"])
        self.assertFalse(opts["paystack"]["enabled"])  # no keys yet: "coming soon"
        self.assertEqual(self.add_account().status_code, 201)
        opts = self.client.get("/api/payments/payments/options/").data
        self.assertTrue(opts["manual"]["enabled"])
        self.assertEqual(opts["manual"]["accounts"][0]["account_number"], "0123456789")

    def test_only_admins_manage_accounts_and_numbers_are_checked(self):
        self.client.force_authenticate(self.buyer)
        self.assertEqual(self.client.post("/api/payments/bank-accounts/", {"bank_name": "X", "account_name": "Y", "account_number": "0123456789"}, format="json").status_code, 403)
        self.client.force_authenticate(self.admin)
        bad = self.client.post("/api/payments/bank-accounts/", {"bank_name": "X", "account_name": "Y", "account_number": "12345"}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_card_payment_refused_while_paystack_is_pending(self):
        self.add_account()
        res = self.place_order("paystack")
        self.assertEqual(res.status_code, 400)
        self.assertIn("coming soon", str(res.data).lower())

    # -- the happy path --

    def test_upload_review_approve_confirms_order(self):
        self.add_account()
        order = self.place_order().data
        self.assertEqual(order["payment_method"], "manual")

        res = self.upload(order, payer_name="Bola Adeyemi", note="Sent from Opay")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["status"], "processing")
        self.assertEqual(self.track(order)["payment_status"], "review")
        self.assertEqual(self.track(order)["bank_transfer"]["status"], "review")

        self.client.force_authenticate(self.admin)
        detail = self.client.get(f"/api/orders/orders/{order['id']}/").data
        self.assertTrue(detail["manual_payment"]["awaiting_review"])
        self.assertTrue(detail["manual_payment"]["proof_url"].startswith("http"))
        self.assertEqual(detail["manual_payment"]["payer_name"], "Bola Adeyemi")
        self.assertEqual(len(self.client.get("/api/orders/orders/", {"payment": "review"}).data), 1)
        self.assertEqual(self.client.get("/api/orders/orders/stats/").data["payments_to_review"], 1)
        self.client.force_authenticate(None)

        approved = self.review(detail["manual_payment"]["id"], "approve")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data["status"], "confirmed")  # ready to pack
        self.assertEqual(approved.data["payment_status"], "paid")
        self.assertEqual(Order.objects.get(id=order["id"]).status, "confirmed")
        # can't approve twice or upload more for a paid order
        self.assertEqual(self.review(detail["manual_payment"]["id"], "approve").status_code, 400)
        self.assertEqual(self.upload(order).status_code, 400)

    def test_reject_with_reason_then_customer_uploads_again(self):
        self.add_account()
        order = self.place_order().data
        payment_id = self.upload(order).data["id"]
        self.assertEqual(self.review(payment_id, "reject").status_code, 400)  # reason required
        self.assertEqual(self.review(payment_id, "reject", "Amount received was ₦5,000, not ₦10,000").status_code, 200)

        info = self.track(order)
        self.assertEqual(info["payment_status"], "failed")
        self.assertEqual(info["bank_transfer"]["status"], "rejected")
        self.assertIn("₦5,000", info["bank_transfer"]["rejection_reason"])

        again = self.upload(order)
        self.assertEqual(again.status_code, 201)
        self.assertNotEqual(again.data["id"], payment_id)
        self.assertEqual(self.track(order)["payment_status"], "review")

    def test_reupload_while_waiting_replaces_the_proof(self):
        self.add_account()
        order = self.place_order().data
        first = self.upload(order).data["id"]
        second = self.upload(order, file=screenshot("better.png")).data["id"]
        self.assertEqual(first, second)
        self.assertEqual(Payment.objects.filter(provider="manual").count(), 1)

    # -- protection --

    def test_upload_needs_the_orders_token_and_a_real_image_or_pdf(self):
        self.add_account()
        order = self.place_order().data
        self.assertEqual(self.upload(order, token="wrong").status_code, 400)
        bad = self.upload(order, file=SimpleUploadedFile("x.exe", b"MZ\x90\x00 not an image", content_type="application/octet-stream"))
        self.assertEqual(bad.status_code, 400)
        pdf = self.upload(order, file=SimpleUploadedFile("receipt.pdf", b"%PDF-1.4\n% bank receipt\n", content_type="application/pdf"))
        self.assertEqual(pdf.status_code, 201, pdf.data)

    def test_buyers_cannot_review_payments(self):
        self.add_account()
        order = self.place_order().data
        payment_id = self.upload(order).data["id"]
        self.client.force_authenticate(self.buyer)
        res = self.client.post(f"/api/payments/payments/{payment_id}/review/", {"decision": "approve"}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(Order.objects.get(id=order["id"]).status, "pending")
