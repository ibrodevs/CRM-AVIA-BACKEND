from collections import defaultdict
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.errors import ApiError
from common.models import AuditEvent
from documents.selectors import documents_visible_to
from finance.models import FinancialObligation
from orders.selectors import orders_visible_to
from services.models import OrderService
from suppliers.models import Supplier


class SupplierWorkspaceView(APIView):
    permission_classes = [require('suppliers.view')]

    def get(self, request, supplier_id):
        supplier = Supplier.objects.filter(pk=supplier_id, tenant_id=request.user.tenant_id, archived_at__isnull=True).first()
        if supplier is None:
            raise ApiError(code='NOT_FOUND', message='Поставщик не найден', status_code=404)
        services = OrderService.objects.filter(tenant_id=request.user.tenant_id, supplier=supplier, archived_at__isnull=True, order__in=orders_visible_to(request.user).filter(archived_at__isnull=True)).select_related('order').order_by('-updated_at', 'id')
        finance = None
        if has_permission(request.user, 'finance.view'):
            balances = defaultdict(lambda: {'accrued': Decimal('0'), 'paid': Decimal('0'), 'debt': Decimal('0'), 'overdue': Decimal('0')})
            for row in FinancialObligation.objects.filter(tenant_id=request.user.tenant_id, service__in=services, archived_at__isnull=True, direction__in=['supplier_payable', 'supplier_refund']).exclude(status='cancelled'):
                sign = -1 if row.direction == 'supplier_refund' else 1
                bucket = balances[row.currency]
                bucket['accrued'] += row.original_amount * sign
                bucket['paid'] += row.paid_amount * sign
                bucket['debt'] += row.outstanding_amount * sign
                if row.due_date and row.due_date < timezone.localdate() and row.status in {'open', 'partial'}:
                    bucket['overdue'] += row.outstanding_amount * sign
            finance = {key: {field: str(value) for field, value in values.items()} for key, values in balances.items()}
        docs = documents_visible_to(request.user).filter(Q(supplier=supplier) | Q(metadata__supplier_id=str(supplier.pk))) if has_permission(request.user, 'documents.view') else []
        ids = [str(value) for value in services.values_list('id', flat=True)]
        history = AuditEvent.objects.filter(tenant_id=request.user.tenant_id).filter(Q(resource_type='Supplier', resource_id=str(supplier.pk)) | Q(resource_type='OrderService', resource_id__in=ids)).select_related('actor').order_by('-occurred_at')[:100]
        return Response({
            'id': str(supplier.pk), 'services_count': services.count(), 'finance': finance,
            'services': [{'id': str(row.pk), 'order': str(row.order_id), 'order_number': row.order.number, 'kind': row.kind, 'title': row.title, 'status': row.status, 'starts_at': row.starts_at, 'ends_at': row.ends_at, 'currency': row.currency, **({'supplier_cost': str(row.supplier_cost) if row.supplier_cost is not None else None} if finance is not None else {})} for row in services[:100]],
            'documents': [{'id': str(row.pk), 'title': row.title, 'kind': row.kind, 'current_version': row.current_version} for row in docs],
            'history': [{'id': str(row.pk), 'action': row.action, 'occurred_at': row.occurred_at, 'actor': row.actor.get_full_name() or row.actor.email if row.actor_id else 'Система'} for row in history],
        })
