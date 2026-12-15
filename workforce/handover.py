"""Transfer a closing operator's unfinished responsibilities in one transaction."""
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import User
from common.audit import audit
from common.errors import ApiError
from common.outbox import emit_event
from orders.models import Order, OrderTask
from orders.services import reassign_order
from services.models import OrderService
from workforce.models import SlaInstance


def handover_candidates(user):
    return User.objects.filter(
        tenant_id=user.tenant_id, status=User.Status.ACTIVE, archived_at__isnull=True,
    ).exclude(pk=user.pk).filter(
        user_roles__role__tenant_id=user.tenant_id,
        user_roles__role__permissions__permission_code='orders.view',
    ).filter(
        user_roles__role__tenant_id=user.tenant_id,
        user_roles__role__permissions__permission_code='orders.change',
    ).distinct().order_by('last_name', 'first_name', 'email')


def pending_work(user):
    active_orders = Order.objects.filter(tenant_id=user.tenant_id, archived_at__isnull=True)
    orders = active_orders.filter(operator=user).exclude(status__in=['completed', 'cancelled'])
    tasks = OrderTask.objects.filter(
        tenant_id=user.tenant_id, assignee=user, archived_at__isnull=True,
        order__in=active_orders, status__in=['open', 'in_progress'],
    )
    services = OrderService.objects.filter(
        tenant_id=user.tenant_id, responsible=user, archived_at__isnull=True, order__in=active_orders,
    ).exclude(status__in=['cancelled', 'refunded', 'failed']).filter(
        Q(ends_at__isnull=True) | Q(ends_at__gte=timezone.now())
    )
    sla = SlaInstance.objects.filter(
        tenant_id=user.tenant_id, assignee=user, archived_at__isnull=True, resolved_at__isnull=True,
    )
    return {'orders': orders, 'tasks': tasks, 'services': services, 'sla': sla}


def pending_summary(work):
    """Counts cover all work; previews are capped without truncating the transfer."""
    return {
        'counts': {name: rows.count() for name, rows in work.items()},
        'orders': [{'id': str(row.pk), 'number': row.number, 'status': row.status} for row in work['orders'].order_by('created_at', 'id')[:100]],
        'tasks': [{'id': str(row.pk), 'title': row.title, 'order': str(row.order_id), 'due_at': row.due_at.isoformat() if row.due_at else None} for row in work['tasks'].order_by(F('due_at').asc(nulls_last=True), 'id')[:100]],
        'services': [{'id': str(row.pk), 'title': row.title, 'order': str(row.order_id), 'deadline': row.ticketing_deadline.isoformat() if row.ticketing_deadline else None} for row in work['services'].order_by(F('ticketing_deadline').asc(nulls_last=True), 'id')[:100]],
    }


def transfer_work(*, shift, recipient, comment, work, request):
    """Caller holds the shift lock and an atomic transaction."""
    actor = request.user
    now = timezone.now()
    counts = {}
    for name, queryset in work.items():
        rows = list(queryset.select_for_update().order_by('id'))
        counts[name] = len(rows)
        for row in rows:
            if name == 'orders':
                reassign_order(order_id=row.pk, user=actor, new_operator=recipient, reason=comment, expected_version=row.version, request=request)
            else:
                field = 'responsible' if name == 'services' else 'assignee'
                setattr(row, field, recipient)
                row.updated_by = actor
                row.updated_at = now
                row.version += 1
                row.save(update_fields=[field, 'updated_by', 'updated_at', 'version'])
                audit(
                    'task.updated' if name == 'tasks' else 'workforce.responsibility_transferred',
                    actor=actor, resource=row, request=request, reason=comment,
                    before={field: str(actor.pk)}, after={field: str(recipient.pk), 'shift': str(shift.pk)},
                )
                if name == 'tasks':
                    emit_event('task.assigned', row, audience_user=recipient)
    result = {
        'from_user': str(actor.pk), 'to_user': str(recipient.pk),
        'to_name': recipient.get_full_name() or recipient.email,
        'comment': comment, 'transferred_at': now.isoformat(), 'counts': counts,
    }
    audit('workforce.shift_handover', actor=actor, resource=shift, request=request, reason=comment, after=result)
    emit_event('workforce.shift_handover', shift, audience_user=recipient, payload=result)
    return result


def validate_recipient(user, recipient_id, comment):
    recipient = handover_candidates(user).filter(pk=recipient_id).first()
    if recipient is None:
        raise ApiError(code='VALIDATION_ERROR', message='Выберите другого активного сотрудника с правом работы с заказами', status_code=400)
    if not comment.strip():
        raise ApiError(code='VALIDATION_ERROR', message='Добавьте комментарий для передачи смены', fields={'handover_comment': ['Обязательное поле']}, status_code=400)
    return recipient
