from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from orders.models import Location, Order, State
from payments.models import Payment
from products.models import Category, Product

User = get_user_model()

ORDERS = '/api/orders/orders/'


class OrderFlowTests(APITestCase):
    def setUp(self):
        cat = Category.objects.create(name='Rice')
        self.rice = Product.objects.create(name='Ofada rice', price=Decimal('10000'), quantity=5, category=cat)
        self.beans = Product.objects.create(name='Oloyin beans', price=Decimal('4000'), quantity=1, category=cat)
        lagos = State.objects.create(name='Lagos', code='LA')
        self.ikeja = Location.objects.create(state=lagos, name='Ikeja', delivery_fee=Decimal('1500'))
        self.admin = User.objects.create_user('boss', 'boss@example.com', 'pass12345', role='admin')
        self.buyer = User.objects.create_user('ada', 'ada@example.com', 'pass12345', role='buyer')

    def guest_order(self, **overrides):
        payload = {
            'items': [{'product_id': self.rice.id, 'quantity': 2}],
            'location_id': self.ikeja.id,
            'detailed_address': '12 Allen Avenue',
            'customer_name': 'Chidi Guest',
            'customer_email': 'chidi@example.com',
            'customer_phone': '0803 123 4567',
        }
        payload.update(overrides)
        return self.client.post(ORDERS, payload, format='json')

    # --- guest checkout -------------------------------------------------

    def test_guest_can_order_without_account(self):
        res = self.guest_order()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data['access_token'])
        self.assertTrue(res.data['is_guest'])
        order = Order.objects.get(order_id=res.data['order_id'])
        self.assertIsNone(order.buyer)
        self.assertEqual(order.customer_phone, '0803 123 4567')
        self.assertEqual(order.total_amount, Decimal('21500'))  # 2 x 10,000 + 1,500 delivery

    def test_guest_must_give_contact_details(self):
        res = self.guest_order(customer_name='', customer_phone='', customer_email='')
        self.assertEqual(res.status_code, 400)
        self.assertIn('customer_name', res.data)
        self.assertIn('customer_phone', res.data)
        self.assertIn('customer_email', res.data)

    def test_signed_in_buyer_order_is_linked_and_uses_account_email(self):
        self.client.force_authenticate(self.buyer)
        res = self.guest_order(customer_email='')
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(order_id=res.data['order_id'])
        self.assertEqual(order.buyer, self.buyer)
        self.assertEqual(order.customer_email, 'ada@example.com')

    # --- stock ----------------------------------------------------------

    def test_ordering_takes_items_out_of_stock(self):
        self.guest_order()
        self.rice.refresh_from_db()
        self.assertEqual(self.rice.quantity, 3)

    def test_cannot_order_more_than_in_stock(self):
        res = self.guest_order(items=[{'product_id': self.beans.id, 'quantity': 2}])
        self.assertEqual(res.status_code, 400)
        self.assertIn('only 1 left', str(res.data))
        self.assertFalse(Order.objects.exists())  # nothing half-created
        self.beans.refresh_from_db()
        self.assertEqual(self.beans.quantity, 1)

    def test_cancelling_returns_stock_and_reopening_takes_it_again(self):
        order_id = self.guest_order().data['id']
        self.client.force_authenticate(self.admin)
        url = f'{ORDERS}{order_id}/update_status/'

        self.client.patch(url, {'status': 'cancelled'}, format='json')
        self.rice.refresh_from_db()
        self.assertEqual(self.rice.quantity, 5)

        self.client.patch(url, {'status': 'cancelled'}, format='json')  # idempotent
        self.rice.refresh_from_db()
        self.assertEqual(self.rice.quantity, 5)

        self.client.patch(url, {'status': 'confirmed'}, format='json')
        self.rice.refresh_from_db()
        self.assertEqual(self.rice.quantity, 3)

    # --- tracking -------------------------------------------------------

    def test_track_by_email_phone_or_token(self):
        data = self.guest_order().data
        ref = data['order_id']
        for params in (
            {'contact': 'CHIDI@example.com'},
            {'contact': '+234 803 123 4567'},
            {'token': data['access_token']},
        ):
            res = self.client.get(f'{ORDERS}track/', {'order_id': ref.lower(), **params})
            self.assertEqual(res.status_code, 200, params)
            self.assertEqual(res.data['status'], 'pending')
            self.assertNotIn('customer_email', res.data)  # tracking view stays minimal

    def test_track_rejects_wrong_details(self):
        ref = self.guest_order().data['order_id']
        for params in ({'contact': 'someone@else.com'}, {'token': 'nope'}, {}):
            res = self.client.get(f'{ORDERS}track/', {'order_id': ref, **params})
            self.assertEqual(res.status_code, 404, params)

    # --- admin-only actions --------------------------------------------

    def test_buyer_cannot_change_status_or_see_stats(self):
        self.client.force_authenticate(self.buyer)
        order_id = self.guest_order().data['id']
        res = self.client.patch(f'{ORDERS}{order_id}/update_status/', {'status': 'delivered'}, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.client.get(f'{ORDERS}stats/').status_code, 403)

    def test_admin_sees_all_orders_with_filters_and_stats(self):
        self.guest_order()
        self.client.force_authenticate(self.buyer)
        self.guest_order(customer_name='Ada Buyer')
        self.client.force_authenticate(self.admin)

        self.assertEqual(len(self.client.get(ORDERS).data), 2)
        self.assertEqual(len(self.client.get(ORDERS, {'customer': 'guest'}).data), 1)
        self.assertEqual(len(self.client.get(ORDERS, {'q': '0803'}).data), 2)
        self.assertEqual(len(self.client.get(ORDERS, {'payment': 'paid'}).data), 0)

        stats = self.client.get(f'{ORDERS}stats/').data
        self.assertEqual(stats['orders_total'], 2)
        self.assertEqual(stats['guest_orders'], 1)
        self.assertEqual(stats['awaiting_payment'], 2)
        self.assertEqual(len(stats['daily']), 30)

    def test_buyer_only_sees_own_orders(self):
        self.guest_order()
        self.client.force_authenticate(self.buyer)
        self.guest_order()
        self.assertEqual(len(self.client.get(ORDERS).data), 1)

    def test_signup_cannot_make_admins(self):
        res = self.client.post('/api/auth/register/', {
            'username': 'sneaky', 'email': 'sneaky@example.com', 'password': 'pass12345', 'role': 'admin',
        }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(User.objects.get(username='sneaky').role, 'buyer')

    def test_only_admins_manage_delivery_areas(self):
        payload = {'state_id': self.ikeja.state_id, 'name': 'Lekki', 'delivery_fee': '2500'}
        self.client.force_authenticate(self.buyer)
        self.assertEqual(self.client.post('/api/orders/locations/', payload, format='json').status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post('/api/orders/locations/', payload, format='json').status_code, 201)


class GuestPaymentTests(APITestCase):
    def setUp(self):
        product = Product.objects.create(name='Garri', price=Decimal('3000'), quantity=10)
        res = self.client.post(ORDERS, {
            'items': [{'product_id': product.id, 'quantity': 1}],
            'customer_name': 'Bola', 'customer_email': 'bola@example.com', 'customer_phone': '08031112222',
        }, format='json')
        self.order = res.data
        self.url = '/api/payments/payments/initiate/'

    def fake_flutterwave(self):
        response = mock.Mock()
        response.json.return_value = {'status': 'success', 'data': {'link': 'https://checkout.example/pay'}}
        response.raise_for_status.return_value = None
        return mock.patch('payments.utils.requests.post', return_value=response)

    def test_guest_pays_with_access_token(self):
        with self.fake_flutterwave():
            res = self.client.post(self.url, {'order_id': self.order['id'], 'access_token': self.order['access_token']}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        payment = Payment.objects.get()
        self.assertIsNone(payment.user)
        self.assertEqual(payment.customer_email, 'bola@example.com')

    def test_cannot_pay_for_someone_elses_order(self):
        with self.fake_flutterwave():
            res = self.client.post(self.url, {'order_id': self.order['id'], 'access_token': 'guess'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Payment.objects.exists())

    def test_successful_verification_confirms_order(self):
        with self.fake_flutterwave():
            tx_ref = self.client.post(
                self.url, {'order_id': self.order['id'], 'access_token': self.order['access_token']}, format='json'
            ).data['tx_ref']
        verify = mock.Mock()
        verify.json.return_value = {'status': 'success', 'data': [{'status': 'successful', 'id': 99, 'flw_ref': 'F1'}]}
        verify.raise_for_status.return_value = None
        with mock.patch('payments.utils.requests.get', return_value=verify):
            res = self.client.post('/api/payments/payments/verify/', {'tx_ref': tx_ref}, format='json')
        self.assertEqual(res.data['status'], 'successful')
        self.assertEqual(Order.objects.get(id=self.order['id']).status, 'confirmed')

    def test_webhook_refused_without_secret(self):
        res = self.client.post('/api/payments/webhook/', {'event': 'charge.completed', 'data': {}}, format='json')
        self.assertEqual(res.status_code, 401)
