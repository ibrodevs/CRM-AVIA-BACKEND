from common.outbox import emit_event
from common.outbox_processors import outbox_processor
from notifications.models import Notification
from orders.models import OrderTask


def notify_task(task, *, event_type, title):
    recipient = task.assignee or task.order.operator
    if recipient is None or not recipient.is_active:
        return
    from accounts.models import UserPreference

    category = "overdue" if "deadline" in event_type or "overdue" in event_type else "task"
    preference = UserPreference.objects.filter(user=recipient).first()
    if preference and preference.notification_categories.get(category) is False:
        return
    notification = Notification.objects.create(
        tenant_id=task.tenant_id,
        user=recipient,
        source="orders",
        event_type=event_type,
        title=title,
        body=f"{task.title} · заказ № {task.order.number}",
        resource_type="Order",
        resource_id=str(task.order_id),
        priority="high" if event_type.endswith("overdue") else "medium",
    )
    from notifications.routing import queue_deliveries

    queue_deliveries(notification, category=category)
    emit_event("notification.created", notification, audience_user=recipient, tenant_id=task.tenant_id)


@outbox_processor("task.assigned")
def task_assigned(event):
    task = (
        OrderTask.objects.filter(pk=event.resource_id, tenant_id=event.tenant_id, archived_at__isnull=True)
        .select_related("order", "assignee")
        .first()
    )
    if task and task.status in {"open", "in_progress"} and task.assignee_id == event.audience_user_id:
        notify_task(task, event_type="task.assigned", title="Вам назначена задача")
