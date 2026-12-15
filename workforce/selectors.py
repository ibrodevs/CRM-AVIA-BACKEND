from django.db.models import CharField, Q
from django.db.models.functions import Cast

from orders.selectors import orders_visible_to
from services.models import OrderService
from workforce.models import SlaInstance


def sla_visible_to(user, orders=None):
    """Team scope never expands the caller's underlying order access."""
    if orders is None:
        orders = orders_visible_to(user).filter(archived_at__isnull=True)
    order_ids = orders.annotate(resource_key=Cast('id', CharField())).values('resource_key')
    service_ids = OrderService.objects.filter(
        tenant_id=user.tenant_id, order__in=orders, archived_at__isnull=True,
    ).annotate(resource_key=Cast('id', CharField())).values('resource_key')
    return SlaInstance.objects.filter(tenant_id=user.tenant_id, archived_at__isnull=True).filter(
        Q(assignee=user)
        | Q(resource_type='Order', resource_id__in=order_ids)
        | Q(resource_type='OrderService', resource_id__in=service_ids)
    )
