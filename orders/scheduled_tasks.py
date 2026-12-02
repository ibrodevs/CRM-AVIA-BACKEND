from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from common.scheduled import scheduled_task
from notifications.models import DeadlineThreshold
from notifications.outbox_handlers import _wants_deadlines
from orders.models import OrderTask
from orders.outbox_handlers import notify_task


@scheduled_task("orders.check_task_deadlines")
def check_task_deadlines():
    now = timezone.now()
    count = 0
    tasks = OrderTask.objects.filter(
        archived_at__isnull=True, status__in=["open", "in_progress"], due_at__lte=now + timedelta(hours=24),
        order__archived_at__isnull=True,
    ).exclude(order__status="cancelled").select_related("order__operator", "assignee")
    for task in tasks:
        recipient = task.assignee or task.order.operator
        if recipient is None or not _wants_deadlines(recipient):
            continue
        overdue = task.due_at < now
        # Moving a deadline must allow a new warning, while repeated scheduler
        # passes for the same due date and recipient must not duplicate it.
        with transaction.atomic():
            _, created = DeadlineThreshold.objects.get_or_create(
                rule_key=f"task_due:{task.due_at.isoformat()}", resource_type="OrderTask",
                resource_id=str(task.id), threshold="overdue" if overdue else "24h", recipient=recipient,
            )
            if created:
                notify_task(task, event_type="task.overdue" if overdue else "task.deadline", title="Задача просрочена" if overdue else "Приближается срок задачи")
                count += 1
    return f"created {count} task notifications"
