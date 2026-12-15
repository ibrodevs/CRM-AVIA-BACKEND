from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from calendar_app.models import Trip
from orders.models import Order
from services.models import OrderService


def refresh_order_trips(order_id):
    from calendar_app.trip_workspace import sync_trip_dates
    for trip in Trip.objects.filter(Q(order_id=order_id) | Q(orders__id=order_id), archived_at__isnull=True, order_links__isnull=False).distinct():
        sync_trip_dates(trip)


@receiver(post_save, sender=OrderService)
@receiver(post_delete, sender=OrderService)
def service_changed(sender, instance, **kwargs):
    transaction.on_commit(lambda order_id=instance.order_id: refresh_order_trips(order_id))


@receiver(post_save, sender=Order)
def order_changed(sender, instance, **kwargs):
    transaction.on_commit(lambda order_id=instance.pk: refresh_order_trips(order_id))
