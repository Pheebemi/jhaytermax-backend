"""Cancel orders that were never paid, so their items go back on sale.

Run it regularly from cron, e.g. every hour:
    python manage.py cancel_unpaid_orders

Skips orders whose bank-transfer receipt is waiting for an admin to check it.
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from orders import notifications
from orders.models import Order
from orders.stock import release_stock


class Command(BaseCommand):
    help = "Cancel unpaid orders older than UNPAID_ORDER_HOURS and return their stock."

    def add_arguments(self, parser):
        parser.add_argument("--hours", type=int, default=None, help="Override UNPAID_ORDER_HOURS")
        parser.add_argument("--dry-run", action="store_true", help="Only list what would be cancelled")

    def handle(self, *args, hours=None, dry_run=False, **options):
        from payments.models import Payment

        hours = hours or settings.UNPAID_ORDER_HOURS
        cutoff = timezone.now() - timedelta(hours=hours)
        paid = Payment.objects.filter(order=OuterRef("pk"), status="successful")
        in_review = Payment.objects.filter(order=OuterRef("pk"), provider="manual", status="processing")
        stale = (
            Order.objects.filter(status="pending", created_at__lt=cutoff)
            .annotate(_paid=Exists(paid), _review=Exists(in_review))
            .filter(_paid=False, _review=False)
        )

        count = 0
        for order in stale:
            if dry_run:
                self.stdout.write(f"would cancel {order.order_id} ({order.created_at:%Y-%m-%d %H:%M})")
                count += 1
                continue
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                if order.status != "pending" or order.is_paid:
                    continue
                release_stock(order)
                order.status = "cancelled"
                order.notes = (order.notes + "\n" if order.notes else "") + f"[Auto-cancelled: not paid within {hours}h]"
                order.save(update_fields=["status", "notes", "updated_at"])
                notifications.unpaid_order_cancelled(order, hours)
            count += 1

        verb = "Would cancel" if dry_run else "Cancelled"
        self.stdout.write(self.style.SUCCESS(f"{verb} {count} unpaid order(s) older than {hours}h."))
