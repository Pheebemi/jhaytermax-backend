"""Helpers shared by the test suites."""
from django.contrib.auth import get_user_model

ORDERS = "/api/orders/orders/"


def shopper():
    """A signed-up customer with no email on the account (so checkout details are what count)."""
    user, _ = get_user_model().objects.get_or_create(username="shopper", defaults={"email": "", "email_verified": True})
    return user


def post_order(client, payload):
    """Place an order. Orders need an account, so if nobody is signed in this signs in
    as a shopper for the request and signs back out afterwards."""
    current = client.handler._force_user
    if current is None:
        client.force_authenticate(shopper())
    try:
        return client.post(ORDERS, payload, format="json")
    finally:
        if current is None:
            client.force_authenticate(None)
