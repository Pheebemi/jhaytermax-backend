from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from orders.models import Location, Order, State
from orders.testing import post_order, shopper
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
        self.buyer = User.objects.create_user('ada', 'ada@example.com', 'pass12345', role='buyer', email_verified=True)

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
        return post_order(self.client, payload)

    # --- guest checkout -------------------------------------------------

    def test_ordering_needs_an_account(self):
        payload = {'items': [{'product_id': self.rice.id, 'quantity': 1}], 'location_id': self.ikeja.id,
                   'customer_name': 'Chidi', 'customer_email': 'chidi@example.com', 'customer_phone': '08031234567'}
        res = self.client.post(ORDERS, payload, format='json')
        self.assertEqual(res.status_code, 401)
        self.assertFalse(Order.objects.exists())

    def test_signed_in_customer_can_order(self):
        res = self.guest_order()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data['access_token'])
        order = Order.objects.get(order_id=res.data['order_id'])
        self.assertEqual(order.buyer, shopper())
        self.assertEqual(order.customer_phone, '0803 123 4567')
        self.assertEqual(order.total_amount, Decimal('21500'))  # 2 x 10,000 + 1,500 delivery

    def test_pickup_point_is_required_and_saved_with_the_order(self):
        self.ikeja.pickup_point = 'Ikeja under-bridge motor park'
        self.ikeja.save()
        res = self.guest_order(location_id=None)
        self.assertEqual(res.status_code, 400)
        self.assertIn('location_id', res.data)
        res = self.guest_order(detailed_address='')
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(order_id=res.data['order_id'])
        self.assertEqual(order.shipping_address, 'Ikeja under-bridge motor park')
        self.ikeja.pickup_point = 'Moved'
        self.ikeja.save()
        order.refresh_from_db()
        self.assertEqual(order.shipping_address, 'Ikeja under-bridge motor park')  # old orders keep their spot

    def test_customer_must_give_contact_details(self):
        res = self.guest_order(customer_name='', customer_phone='', customer_email='')
        self.assertEqual(res.status_code, 400)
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
        # A guest order from before accounts were required
        Order.objects.create(customer_name='Chidi Guest', customer_phone='0803 123 4567', total_amount=Decimal('21500'))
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


@override_settings(PAYMENT_PROVIDER='flutterwave')
class GuestPaymentTests(APITestCase):
    """Legacy Flutterwave path (kept so payments started with it can still complete)."""

    def setUp(self):
        product = Product.objects.create(name='Garri', price=Decimal('3000'), quantity=10)
        res = post_order(self.client, {
            'items': [{'product_id': product.id, 'quantity': 1}],
            'customer_name': 'Bola', 'customer_email': 'bola@example.com', 'customer_phone': '08031112222',
        })
        self.order = res.data
        self.url = '/api/payments/payments/initiate/'

    def fake_flutterwave(self):
        response = mock.Mock()
        response.json.return_value = {'status': 'success', 'data': {'link': 'https://checkout.example/pay'}}
        response.raise_for_status.return_value = None
        return mock.patch('payments.utils.requests.post', return_value=response)

    def test_customer_pays_with_access_token(self):
        with self.fake_flutterwave():
            res = self.client.post(self.url, {'order_id': self.order['id'], 'access_token': self.order['access_token']}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        payment = Payment.objects.get()
        self.assertEqual(payment.user, shopper())  # linked to the account that placed the order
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


class DeliveryAreaTests(APITestCase):
    """Admin sets up where they deliver and the fee; shoppers pick from it at checkout."""

    def setUp(self):
        self.admin = User.objects.create_user('boss', 'boss@example.com', 'pass12345', role='admin')
        self.client.force_authenticate(self.admin)

    def test_admin_can_add_several_states_without_codes(self):
        # Used to fail on the second state: blank codes collided on the unique field.
        for name in ('Oyo', 'Ogun', 'Kano'):
            res = self.client.post('/api/orders/states/', {'name': name}, format='json')
            self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            dict(State.objects.values_list('name', 'code')), {'Oyo': 'OY', 'Ogun': 'OG', 'Kano': 'KN'}
        )

    def test_unknown_state_names_get_unique_codes_and_duplicates_are_refused(self):
        a = self.client.post('/api/orders/states/', {'name': 'Region One'}, format='json').data
        b = self.client.post('/api/orders/states/', {'name': 'Region Two'}, format='json').data
        self.assertNotEqual(a['code'], b['code'])
        dup = self.client.post('/api/orders/states/', {'name': 'region one'}, format='json')
        self.assertEqual(dup.status_code, 400)

    def test_add_all_nigerian_states_is_idempotent(self):
        State.objects.create(name='Lagos', code='LA')
        res = self.client.post('/api/orders/states/add_nigeria/')
        self.assertEqual(res.data['added'], 36)
        self.assertEqual(State.objects.count(), 37)
        self.assertEqual(self.client.post('/api/orders/states/add_nigeria/').data['added'], 0)

    def test_buyers_cannot_add_states(self):
        self.client.force_authenticate(User.objects.create_user('ada', 'ada@example.com', 'pass12345'))
        self.assertEqual(self.client.post('/api/orders/states/add_nigeria/').status_code, 403)
        self.assertEqual(self.client.post('/api/orders/states/', {'name': 'Oyo'}, format='json').status_code, 403)

    def test_shoppers_only_see_states_with_an_active_area_and_the_fee(self):
        oyo = State.objects.create(name='Oyo', code='OY')
        State.objects.create(name='Kano', code='KN')  # no areas yet
        self.client.post('/api/orders/locations/', {'state_id': oyo.id, 'name': 'Bodija', 'delivery_fee': '1500'}, format='json')
        off = self.client.post('/api/orders/locations/', {'state_id': oyo.id, 'name': 'Ring Road', 'delivery_fee': '900'}, format='json').data
        self.client.patch(f"/api/orders/locations/{off['id']}/", {'is_active': False}, format='json')

        self.client.force_authenticate(None)
        states = self.client.get('/api/orders/states/').data
        self.assertEqual([s['name'] for s in states], ['Oyo'])
        areas = self.client.get('/api/orders/locations/', {'state_id': oyo.id}).data
        self.assertEqual([(a['name'], a['delivery_fee']) for a in areas], [('Bodija', '1500.00')])

    def test_duplicate_area_in_same_state_is_refused(self):
        oyo = State.objects.create(name='Oyo', code='OY')
        payload = {'state_id': oyo.id, 'name': 'Bodija', 'delivery_fee': '1500'}
        self.assertEqual(self.client.post('/api/orders/locations/', payload, format='json').status_code, 201)
        payload['name'] = ' bodija '
        self.assertEqual(self.client.post('/api/orders/locations/', payload, format='json').status_code, 400)

    def test_checkout_charges_the_admins_fee(self):
        oyo = State.objects.create(name='Oyo', code='OY')
        area = self.client.post('/api/orders/locations/', {'state_id': oyo.id, 'name': 'Bodija', 'delivery_fee': '2500'}, format='json').data
        product = Product.objects.create(name='Garri', price=Decimal('3000'), quantity=5)
        self.client.force_authenticate(None)
        res = post_order(self.client, {
            'items': [{'product_id': product.id, 'quantity': 2}], 'location_id': area['id'],
            'customer_name': 'Bola', 'customer_email': 'b@example.com', 'customer_phone': '08031112222',
        })
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data['delivery_fee']), Decimal('2500'))
        self.assertEqual(Decimal(res.data['total_amount']), Decimal('8500'))

    # --- regression: switched-off items must stay editable by admins -------

    def test_area_switched_off_can_be_switched_back_on_and_edited(self):
        oyo = State.objects.create(name='Oyo', code='OY')
        area = self.client.post('/api/orders/locations/', {'state_id': oyo.id, 'name': 'Bodija', 'delivery_fee': '1500'}, format='json').data
        url = f"/api/orders/locations/{area['id']}/"
        self.assertEqual(self.client.patch(url, {'is_active': False}, format='json').status_code, 200)
        # Editing the fee of a switched-off area, then switching it back on.
        self.assertEqual(self.client.patch(url, {'delivery_fee': '1700'}, format='json').status_code, 200)
        res = self.client.patch(url, {'is_active': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['is_active'])
        self.assertEqual(res.data['delivery_fee'], '1700.00')

    def test_state_with_no_areas_or_switched_off_can_be_edited_and_deleted(self):
        empty = self.client.post('/api/orders/states/', {'name': 'Kano'}, format='json').data
        url = f"/api/orders/states/{empty['id']}/"
        self.assertEqual(self.client.patch(url, {'is_active': False}, format='json').status_code, 200)
        self.assertEqual(self.client.patch(url, {'is_active': True}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_switched_off_area_or_state_hidden_from_shoppers_and_refused_at_checkout(self):
        oyo = State.objects.create(name='Oyo', code='OY')
        area = Location.objects.create(state=oyo, name='Bodija', delivery_fee=Decimal('1500'))
        product = Product.objects.create(name='Garri', price=Decimal('3000'), quantity=5)
        order = {
            'items': [{'product_id': product.id, 'quantity': 1}], 'location_id': area.id,
            'customer_name': 'Bola', 'customer_email': 'b@example.com', 'customer_phone': '08031112222',
        }
        self.client.patch(f'/api/orders/states/{oyo.id}/', {'is_active': False}, format='json')
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/orders/states/').data, [])
        self.assertEqual(self.client.get(f'/api/orders/locations/{area.id}/').status_code, 404)
        self.assertEqual(post_order(self.client, order).status_code, 400)


class BuyerAccessTokenTests(APITestCase):
    def test_owner_gets_token_others_do_not(self):
        product = Product.objects.create(name='Garri', price=Decimal('3000'), quantity=5)
        buyer = User.objects.create_user('ada', 'ada@example.com', 'pass12345', email_verified=True)
        admin = User.objects.create_user('boss', 'boss@example.com', 'pass12345', role='admin')
        self.client.force_authenticate(buyer)
        order = self.client.post(ORDERS, {
            'items': [{'product_id': product.id, 'quantity': 1}], 'customer_name': 'Ada', 'customer_phone': '08031112222',
        }, format='json').data
        mine = self.client.get(ORDERS).data[0]
        self.assertEqual(mine['access_token'], order['access_token'])
        self.client.force_authenticate(admin)
        self.assertIsNone(self.client.get(f"{ORDERS}{order['id']}/").data['access_token'])


class AdminAddressTests(APITestCase):
    def test_django_admin_lives_at_blue_not_admin(self):
        self.assertEqual(self.client.get('/blue/login/').status_code, 200)
        self.assertEqual(self.client.get('/admin/login/').status_code, 404)
