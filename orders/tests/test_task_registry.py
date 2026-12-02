from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from common.models import AuditEvent
from conftest import make_user
from crm.models import Person
from notifications.models import Notification
from orders.models import Order, OrderTask
from orders.scheduled_tasks import check_task_deadlines

pytestmark = pytest.mark.django_db


def order_for(tenant, user, number="ORD-TASK"):
    person = Person.objects.create(tenant=tenant, surname="Клиент", given_name="Тест")
    return Order.objects.create(tenant=tenant, number=number, client_person=person, operator=user, created_by=user)


def test_task_lifecycle_assignment_and_history(admin_client, admin_user, tenant, operator_user):
    order = order_for(tenant, admin_user)
    created = admin_client.post("/api/v1/tasks/", {
        "order": str(order.pk), "title": "Проверить документы", "description": "Уточнить срок паспорта",
        "assignee": str(operator_user.pk), "due_at": (timezone.now() + timedelta(hours=2)).isoformat(),
    })
    assert created.status_code == 201, created.content
    task = created.json()
    assert task["order_number"] == order.number
    url = f"/api/v1/orders/{order.pk}/tasks/{task['id']}/"
    assert admin_client.get(url).json()["description"] == "Уточнить срок паспорта"
    call_command("run_jobs", "--once")
    assert Notification.objects.filter(user=operator_user, event_type="task.assigned").count() == 1
    assert admin_client.patch(url, {"status": "in_progress"}).json()["status"] == "in_progress"
    completed = admin_client.patch(url, {"status": "completed"})
    assert completed.json()["completed_at"] is not None
    reopened = admin_client.patch(url, {"status": "open"})
    assert reopened.json()["completed_at"] is None
    assert admin_client.patch(url, {"status": "cancelled"}).json()["status"] == "cancelled"
    assert admin_client.patch(url, {"status": "invented"}).status_code == 400
    assert AuditEvent.objects.filter(resource_type="OrderTask", resource_id=task["id"], action="task.updated").count() == 4


def test_task_registry_filters_and_isolates_orders(operator_client, operator_user, tenant, other_tenant, admin_user):
    own = order_for(tenant, operator_user)
    now = timezone.now()
    late = OrderTask.objects.create(tenant=tenant, order=own, title="Просроченный паспорт", due_at=now - timedelta(hours=1), assignee=operator_user)
    OrderTask.objects.create(tenant=tenant, order=own, title="Завершённая", due_at=now - timedelta(days=1), status="completed")
    other = order_for(tenant, admin_user, "ORD-OTHER")
    hidden = OrderTask.objects.create(tenant=tenant, order=other, title="Недоступная")
    outsider = make_user(other_tenant, "other-task@test.local", "operator")
    foreign = order_for(other_tenant, outsider, "ORD-FOREIGN")
    OrderTask.objects.create(tenant=other_tenant, order=foreign, title="Чужая")
    response = operator_client.get("/api/v1/tasks/", {"overdue": "true", "mine": "true", "q": "паспорт"})
    assert [row["id"] for row in response.json()["results"]] == [str(late.pk)]
    assert operator_client.get(f"/api/v1/orders/{other.pk}/tasks/{hidden.pk}/").status_code == 404
    assert operator_client.post("/api/v1/tasks/", {"order": str(foreign.pk), "title": "Внедрение"}).status_code == 404
    assert operator_client.get("/api/v1/tasks/", {"order": "invalid"}).status_code == 400
    assert operator_client.get("/api/v1/tasks/", {"ordering": "password"}).status_code == 400


def test_task_deadlines_are_deduplicated_and_follow_rescheduling(tenant, operator_user):
    order = order_for(tenant, operator_user)
    task = OrderTask.objects.create(tenant=tenant, order=order, title="Дедлайн", assignee=operator_user, due_at=timezone.now() + timedelta(hours=2))
    check_task_deadlines()
    check_task_deadlines()
    assert Notification.objects.filter(event_type="task.deadline").count() == 1
    task.due_at = timezone.now() - timedelta(hours=1)
    task.save()
    check_task_deadlines()
    check_task_deadlines()
    assert Notification.objects.filter(event_type="task.overdue").count() == 1
    task.status = "cancelled"
    task.save()
    check_task_deadlines()
    assert Notification.objects.count() == 2


def test_assignee_can_work_on_task_without_receiving_order_access(operator_client, operator_user, tenant, admin_user):
    order = order_for(tenant, admin_user)
    task = OrderTask.objects.create(tenant=tenant, order=order, title="Назначена мне", assignee=operator_user)
    response = operator_client.get("/api/v1/tasks/", {"mine": "true"})
    assert response.json()["results"][0]["id"] == str(task.pk)
    assert operator_client.get(f"/api/v1/orders/{order.pk}/").status_code == 404
    response = operator_client.patch(f"/api/v1/orders/{order.pk}/tasks/{task.pk}/", {"status": "completed"})
    assert response.status_code == 200, response.content
    assert operator_client.get("/api/v1/tasks/", {"mine": "true", "status": "completed"}).json()["count"] == 1
