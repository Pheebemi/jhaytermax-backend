"""Keep product stock in step with orders.

An order takes its items out of stock when it is placed, and gives them back if it
is cancelled. `Order.stock_reserved` records which state an order is in, so these
functions are safe to call more than once.
"""
from django.db import transaction
from django.db.models import F
from rest_framework import serializers


@transaction.atomic
def reserve_stock(order):
    from products.models import Product

    if order.stock_reserved:
        return
    items = list(order.items.all())
    locked = Product.objects.select_for_update().in_bulk([i.product_id for i in items])

    short = []
    for item in items:
        product = locked[item.product_id]
        if product.quantity < item.quantity:
            left = product.quantity
            short.append(f"{product.name} (only {left} left)" if left else f"{product.name} (sold out)")
    if short:
        raise serializers.ValidationError({'items': 'Not enough stock for: ' + ', '.join(short) + '.'})

    for item in items:
        Product.objects.filter(pk=item.product_id).update(quantity=F('quantity') - item.quantity)
    order.stock_reserved = True
    order.save(update_fields=['stock_reserved', 'updated_at'])


@transaction.atomic
def release_stock(order):
    from products.models import Product

    if not order.stock_reserved:
        return
    for item in order.items.all():
        Product.objects.filter(pk=item.product_id).update(quantity=F('quantity') + item.quantity)
    order.stock_reserved = False
    order.save(update_fields=['stock_reserved', 'updated_at'])
