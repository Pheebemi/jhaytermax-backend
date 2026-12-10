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
