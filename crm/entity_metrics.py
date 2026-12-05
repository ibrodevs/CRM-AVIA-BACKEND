"""Live entity totals. Amounts in different currencies are never added together."""
from django.db.models import Count, F, Max, Sum


def customer_metrics_batch(tenant_id, field, customer_ids):
    """Calculate a page of totals with three queries, preserving currency buckets."""
    from finance.models import FinancialObligation
    from orders.models import Order
    from services.models import OrderService

    if field not in {"client_person", "client_company"}:
        raise ValueError("Unsupported customer field")
    result = {ident: {"orders": 0, "spent": {}, "debt": {}} for ident in customer_ids}
    if not result:
        return result
    orders = Order.objects.filter(
        tenant_id=tenant_id, archived_at__isnull=True, **{f"{field}_id__in": result}
    )
    for row in orders.values(f"{field}_id").annotate(total=Count("id")):
        result[row[f"{field}_id"]]["orders"] = row["total"]
    services = OrderService.objects.filter(
        tenant_id=tenant_id, archived_at__isnull=True, order__in=orders
    ).exclude(status__in=["cancelled", "refunded"])
    key = f"order__{field}_id"
    for row in services.values(key, "currency").annotate(amount=Sum("client_total")):
        result[row[key]]["spent"][row["currency"]] = str(row["amount"] or 0)
    obligations = FinancialObligation.objects.filter(
        tenant_id=tenant_id, archived_at__isnull=True, order__in=orders,
        direction="client_receivable", status__in=["open", "partial"],
    )
    for row in obligations.values(key, "currency").annotate(amount=Sum(F("original_amount") - F("paid_amount"))):
        result[row[key]]["debt"][row["currency"]] = str(row["amount"] or 0)
    return result


def supplier_metrics_batch(tenant_id, supplier_ids):
    from aftersales.models import AfterSaleCase
    from services.models import OrderService

    result = {ident: {"bookings": 0, "issues": 0, "refunds": 0, "last_used": None} for ident in supplier_ids}
    if not result:
        return result
    rows = OrderService.objects.filter(
        tenant_id=tenant_id, supplier_id__in=result, archived_at__isnull=True
    ).values("supplier_id", "status").annotate(total=Count("id"), latest=Max("updated_at"))
    for row in rows:
        metrics = result[row["supplier_id"]]
        if row["status"] in {"booked", "confirmed", "issued"}:
            metrics["bookings"] += row["total"]
        if row["status"] == "issued":
            metrics["issues"] = row["total"]
        metrics["last_used"] = max(filter(None, [metrics["last_used"], row["latest"]]))
    refunds = AfterSaleCase.objects.filter(
        tenant_id=tenant_id, supplier_id__in=result, type="refund", status="completed", archived_at__isnull=True
    ).values("supplier_id").annotate(total=Count("id"))
    for row in refunds:
        result[row["supplier_id"]]["refunds"] = row["total"]
    return result


def customer_metrics(tenant_id, **customer):
    from finance.models import FinancialObligation
    from orders.models import Order
    from services.models import OrderService

    orders = Order.objects.filter(tenant_id=tenant_id, archived_at__isnull=True, **customer)
    services = OrderService.objects.filter(tenant_id=tenant_id, archived_at__isnull=True, order__in=orders).exclude(status__in=['cancelled', 'refunded'])
    obligations = FinancialObligation.objects.filter(tenant_id=tenant_id, archived_at__isnull=True, order__in=orders, direction='client_receivable', status__in=['open', 'partial'])
    return {
        'orders': orders.count(),
        'spent': {row['currency']: str(row['amount'] or 0) for row in services.values('currency').annotate(amount=Sum('client_total'))},
        'debt': {row['currency']: str(row['amount'] or 0) for row in obligations.values('currency').annotate(amount=Sum(F('original_amount') - F('paid_amount')))},
    }


def supplier_metrics(supplier):
    from aftersales.models import AfterSaleCase
    from services.models import OrderService

    services = OrderService.objects.filter(tenant_id=supplier.tenant_id, supplier=supplier, archived_at__isnull=True)
    counts = {row['status']: row['total'] for row in services.values('status').annotate(total=Count('id'))}
    latest = services.order_by('-updated_at').values_list('updated_at', flat=True).first()
    return {'bookings': sum(counts.get(status, 0) for status in ['booked', 'confirmed', 'issued']), 'issues': counts.get('issued', 0), 'refunds': AfterSaleCase.objects.filter(tenant_id=supplier.tenant_id, supplier=supplier, type='refund', status='completed', archived_at__isnull=True).count(), 'last_used': latest}
