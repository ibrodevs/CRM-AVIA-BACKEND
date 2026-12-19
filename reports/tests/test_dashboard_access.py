from datetime import timedelta

import pytest
from django.utils import timezone

from calendar_app.models import Trip
from crm.models import Person
from integrations.models import IntegrationIncident
from orders.models import Order, OrderTask
from services.models import OrderService

pytestmark = pytest.mark.django_db


def make_order(tenant, operator, number, **extra):
    person = Person.objects.create(tenant=tenant, surname="Клиент", given_name="Тест")
    return Order.objects.create(
        tenant=tenant, client_person=person, operator=operator, number=number, **extra
    )


def test_operator_dashboard_does_not_disclose_colleagues_orders(
    operator_client, operator_user, admin_user, tenant
):
    now = timezone.now()
    own = make_order(tenant, operator_user, "OWN")
    hidden = make_order(tenant, admin_user, "HIDDEN")
    archived = make_order(tenant, operator_user, "ARCHIVED", archived_at=now)
    for order in (own, hidden, archived):
        Trip.objects.create(tenant=tenant, order=order, starts_at=now, title=order.number)
        OrderService.objects.create(
            tenant=tenant,
            order=order,
            kind="rail",
            status="booked",
            title=order.number,
            ticketing_deadline=now + timedelta(hours=1),
        )
    IntegrationIncident.objects.create(
        tenant=tenant,
        error_code="SECRET",
        sanitized_error="Internal configuration",
        operation="search",
        severity="critical",
    )
    for scope in ("my", "team"):
        response = operator_client.get("/api/v1/dashboard/", {"role_scope": scope})
        assert response.status_code == 200
        body = response.json()
        assert [row["id"] for row in body["recent_orders"]] == [str(own.pk)]
        assert [row["title"] for row in body["trips_today"]] == ["OWN"]
        assert [row["title"] for row in body["attention"]] == ["OWN"]
        assert [row["title"] for row in body["deadlines"]] == ["OWN"]
        assert body["warnings"] == []
        assert body["integration_incidents"] == {"open": 0, "critical": 0}


def test_dashboard_task_count_not_limited_to_preview(operator_client, operator_user, tenant):
    order = make_order(tenant, operator_user, "TASKS")
    for i in range(25):
        OrderTask.objects.create(tenant=tenant, order=order, title=f"Задача {i}", assignee=operator_user)
    OrderTask.objects.create(
        tenant=tenant, order=order, title="Архив", assignee=operator_user, archived_at=timezone.now()
    )
    body = operator_client.get("/api/v1/dashboard/").json()
    assert body["kpi"]["tasks_open"] == 25
    assert len(body["my_tasks"]) == 20
    assert "Архив" not in {row["title"] for row in body["my_tasks"]}


def test_dashboard_scope_applies_to_linked_lists_and_archived_services(
    admin_client, admin_user, operator_user, tenant
):
    own = make_order(tenant, admin_user, "ADMIN")
    colleague = make_order(tenant, operator_user, "COLLEAGUE")
    now = timezone.now()
    for order in (own, colleague):
        Trip.objects.create(tenant=tenant, order=order, starts_at=now, title=order.number)
        OrderService.objects.create(
            tenant=tenant,
            order=order,
            kind="rail",
            status="booked",
            title=order.number,
            ticketing_deadline=now + timedelta(hours=1),
        )
    OrderService.objects.create(
        tenant=tenant,
        order=own,
        kind="rail",
        status="booked",
        title="ARCHIVED",
        archived_at=now,
        ticketing_deadline=now + timedelta(hours=1),
    )
    for scope, names in [("my", {"ADMIN"}), ("team", {"ADMIN", "COLLEAGUE"})]:
        body = admin_client.get("/api/v1/dashboard/", {"role_scope": scope}).json()
        assert {row["title"] for row in body["trips_today"]} == names
        assert {row["title"] for row in body["attention"]} == names
    assert admin_client.get("/api/v1/dashboard/", {"role_scope": "invalid"}).status_code == 400


def test_sla_team_queue_and_dashboard_respect_order_access(
    operator_client, operator_user, admin_user, tenant
):
    from workforce.models import SlaInstance, SlaPolicy

    own = make_order(tenant, operator_user, "OWN-SLA")
    hidden = make_order(tenant, admin_user, "HIDDEN-SLA")
    policy = SlaPolicy.objects.create(tenant=tenant, event_type="order.*", response_minutes=15)
    for order in (own, hidden):
        SlaInstance.objects.create(
            tenant=tenant,
            policy=policy,
            resource_type="Order",
            resource_id=str(order.pk),
            assignee=admin_user,
            started_at=timezone.now(),
        )
    rows = operator_client.get("/api/v1/sla/queue/?scope=team").json()
    assert [row["resource_id"] for row in rows] == [str(own.pk)]
    assert operator_client.get("/api/v1/dashboard/?role_scope=team").json()["sla"]["open"] == 1
    assert operator_client.get("/api/v1/dashboard/?role_scope=tenant").json()["sla"]["open"] == 1
    assert operator_client.get("/api/v1/dashboard/?from=invalid").status_code == 400


def test_dashboard_new_today_uses_profile_midnight_not_utc_date(
    operator_client, operator_user, tenant, monkeypatch
):
    from datetime import datetime
    from datetime import timezone as datetime_timezone

    now = datetime(2026, 12, 18, 20, 0, tzinfo=datetime_timezone.utc)
    monkeypatch.setattr("reports.views.timezone.now", lambda: now)
    operator_user.timezone = "Asia/Bishkek"
    operator_user.save(update_fields=["timezone"])
    today = make_order(tenant, operator_user, "LOCAL-TODAY")
    previous = make_order(tenant, operator_user, "LOCAL-YESTERDAY")
    type(today).objects.filter(pk=today.pk).update(created_at=now)
    type(previous).objects.filter(pk=previous.pk).update(created_at=now - timedelta(hours=3))
    body = operator_client.get("/api/v1/dashboard/").json()
    assert body["orders"]["new_today"] == 1
    assert body["kpi"]["orders_new_today"] == 1
