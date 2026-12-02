from copy import deepcopy

import pytest

from accounts.models import OrgUnit, Role, RolePermission, UserPreference
from common.models import SavedFilter, WorkspaceSetting
from conftest import auth_client, make_user
from crm.models import Person
from notifications.models import Notification, NotificationDelivery
from notifications.routing import queue_deliveries
from orders.models import Order
from orders.selectors import orders_visible_to

pytestmark = pytest.mark.django_db
FILTERS = "/api/v1/saved-filters/"
WORKFLOW = "/api/v1/order-workflow/"


def make_order(tenant, operator, number, **extra):
    person = Person.objects.create(tenant=tenant, surname="Проверка", given_name=number)
    return Order.objects.create(
        tenant=tenant, client_person=person, operator=operator, number=number, **extra
    )


def test_filter_scopes_permissions_and_versions(
    tenant, other_tenant, admin_client, operator_client, operator_user
):
    dept = OrgUnit.objects.create(tenant=tenant, name="Продажи", status="approved")
    operator_user.org_unit = dept
    operator_user.save()
    base = {"namespace": "orders", "name": "Активные", "filters": {"status": "new"}}
    personal = operator_client.post(FILTERS, {**base, "scope": "personal"}).json()
    assert personal["can_manage"] is True
    assert operator_client.post(FILTERS, {**base, "scope": "tenant"}).status_code == 403
    org = admin_client.post(FILTERS, {**base, "scope": "tenant"}).json()
    team = admin_client.post(FILTERS, {**base, "scope": "department", "department": dept.pk}).json()
    rows = operator_client.get(FILTERS, {"namespace": "orders"}).json()["items"]
    assert {r["id"] for r in rows} == {personal["id"], org["id"], team["id"]}
    assert operator_client.patch(f"{FILTERS}{org['id']}/", {"version": 1, "filters": {}}).status_code == 403
    assert operator_client.delete(f"{FILTERS}{team['id']}/", {"version": 1}, format="json").status_code == 403
    assert (
        admin_client.patch(f"{FILTERS}{org['id']}/", {"version": 1, "filters": {"q": "обновлено"}}).json()[
            "version"
        ]
        == 2
    )
    assert admin_client.patch(f"{FILTERS}{org['id']}/", {"version": 1, "filters": {}}).status_code == 409
    assert admin_client.get(FILTERS, {"namespace": "orders"}).json()["items"][0]["id"] != personal["id"]
    outsider = auth_client(make_user(tenant, "no-dept@test.local", "operator"))
    assert {r["id"] for r in outsider.get(FILTERS, {"namespace": "orders"}).json()["items"]} == {org["id"]}
    foreign = auth_client(make_user(other_tenant, "foreign-filters@test.local", "admin"))
    assert foreign.get(FILTERS, {"namespace": "orders"}).json()["items"] == []
    assert foreign.patch(f"{FILTERS}{org['id']}/", {"version": 2, "filters": {}}).status_code == 404
    assert foreign.post(FILTERS, {**base, "scope": "department", "department": dept.pk}).status_code == 400
    RolePermission.objects.create(
        role=Role.objects.get(tenant=tenant, code="operator"), permission_code="filters.manage_department"
    )
    assert (
        operator_client.patch(
            f"{FILTERS}{team['id']}/", {"version": 1, "filters": {"q": "отдел"}}
        ).status_code
        == 200
    )
    assert operator_client.patch(f"{FILTERS}{org['id']}/", {"version": 2, "filters": {}}).status_code == 403
    assert (
        operator_client.patch(f"{FILTERS}{personal['id']}/", {"version": 1, "scope": "tenant"}).status_code
        == 400
    )
    assert (
        operator_client.delete(f"{FILTERS}{personal['id']}/", {"version": 1}, format="json").status_code
        == 204
    )


def test_operator_visibility_changes_and_tenant_boundary(
    tenant, other_tenant, admin_client, operator_client, operator_user
):
    dept = OrgUnit.objects.create(tenant=tenant, name="Продажи", status="approved")
    operator_user.org_unit = dept
    operator_user.save()
    colleague = make_user(tenant, "colleague@test.local", "operator", org_unit=dept)
    stranger = make_user(tenant, "another-team@test.local", "operator")
    own = make_order(tenant, operator_user, "own")
    created = make_order(tenant, stranger, "created", created_by=operator_user)
    team = make_order(tenant, colleague, "team")
    other = make_order(tenant, stranger, "other")
    make_order(other_tenant, None, "foreign")

    def ids():
        return set(
            orders_visible_to(type(operator_user).objects.get(pk=operator_user.pk)).values_list(
                "pk", flat=True
            )
        )

    assert ids() == {own.pk, created.pk}
    path = f"/api/v1/users/{operator_user.pk}/order-visibility/"
    assert operator_client.put(path, {"order_visibility": "tenant"}).status_code == 403
    assert admin_client.put(path, {"order_visibility": "department"}).status_code == 200
    assert ids() == {own.pk, created.pk, team.pk}
    assert admin_client.put(path, {"order_visibility": "tenant"}).status_code == 200
    assert ids() == {own.pk, created.pk, team.pk, other.pk}
    assert admin_client.put(path, {"order_visibility": "own"}).status_code == 200
    assert ids() == {own.pk, created.pk}
    assert (
        admin_client.put(
            f"/api/v1/users/{stranger.pk}/order-visibility/", {"order_visibility": "department"}
        ).status_code
        == 400
    )
    foreign_user = make_user(other_tenant, "foreign-access@test.local")
    assert (
        admin_client.put(
            f"/api/v1/users/{foreign_user.pk}/order-visibility/", {"order_visibility": "tenant"}
        ).status_code
        == 404
    )


def test_workflow_custom_status_transition_business_guards(
    tenant, admin_client, operator_client, operator_user
):
    config = admin_client.get(WORKFLOW).json()
    config["statuses"].append({"code": "custom_review", "name": "Проверка клиента", "color": "#e11d48"})
    config["statuses"][0]["name"] = "Новая заявка"
    config["transitions"]["new"].append("custom_review")
    config["transitions"]["custom_review"] = ["in_progress", "paid", "completed"]
    saved = admin_client.put(WORKFLOW, config, format="json")
    assert saved.status_code == 200, saved.content
    assert admin_client.put(WORKFLOW, config, format="json").status_code == 409
    assert operator_client.put(WORKFLOW, saved.json(), format="json").status_code == 403
    assert (
        admin_client.patch(
            "/api/v1/workspace-settings/order-workflow/?scope=tenant",
            {"version": 1, "value": {}},
            format="json",
        ).status_code
        == 400
    )
    order = make_order(tenant, operator_user, "custom")
    response = operator_client.post(
        f"/api/v1/orders/{order.pk}/transition/", {"target_status": "custom_review", "version": order.version}
    )
    assert response.status_code == 200, response.content
    assert response.json()["status_display"] == "Проверка клиента"
    assert response.json()["status_color"] == "#e11d48"
    from services.models import OrderService

    OrderService.objects.create(
        tenant=tenant, order=order, kind="avia", title="Не оформлена", status="booked"
    )
    for target in ["paid", "completed"]:
        assert (
            operator_client.post(
                f"/api/v1/orders/{order.pk}/transition/",
                {"target_status": target, "version": response.json()["version"]},
            ).status_code
            == 422
        )
    used = saved.json()
    used["statuses"] = [s for s in used["statuses"] if s["code"] != "custom_review"]
    assert admin_client.put(WORKFLOW, used, format="json").status_code == 400
    bad = deepcopy(saved.json())
    bad["transitions"]["paid"].append("custom_review")
    assert admin_client.put(WORKFLOW, bad, format="json").status_code == 400
    bad = deepcopy(saved.json())
    bad["statuses"] = [s for s in bad["statuses"] if s["code"] != "new"]
    assert admin_client.put(WORKFLOW, bad, format="json").status_code == 400


def test_notification_routing_preserves_crm_and_event_overrides(tenant, operator_user):
    UserPreference.objects.update_or_create(
        user=operator_user,
        defaults={
            "notification_channels": {
                "incrm": False,
                "desktop": False,
                "email": True,
                "telegram": False,
                "max": True,
            },
            "notification_categories": {"route:task:email": False, "route:task:telegram": True},
        },
    )
    notification = Notification.objects.create(
        tenant=tenant, user=operator_user, title="Проверка", event_type="task.assigned"
    )
    queue_deliveries(notification, category="task")
    queue_deliveries(notification, category="task")
    assert set(
        NotificationDelivery.objects.filter(notification=notification).values_list("channel", flat=True)
    ) == {"desktop", "telegram", "max"}


def test_legacy_filter_presets_migrate_without_losing_originals(tenant, operator_user):
    from importlib import import_module

    from django.apps import apps
    from django.db import connection

    setting = WorkspaceSetting.objects.create(
        tenant=tenant,
        owner=operator_user,
        namespace="task-filters",
        value={"items": [{"name": "Мои задачи", "filters": {"mine": True}}, None]},
    )
    migrate = import_module("common.migrations.0006_migrate_saved_filters").migrate_presets
    with connection.schema_editor() as editor:
        migrate(apps, editor)
        migrate(apps, editor)
    row = SavedFilter.objects.get(owner=operator_user, namespace="tasks")
    assert row.filters == {"mine": True}
    assert row.scope == "personal"
    assert WorkspaceSetting.objects.filter(pk=setting.pk).exists()


def test_native_max_notification_uses_official_auth_and_recipient(settings, monkeypatch):
    from common import transports

    settings.MAX_BOT_TOKEN = "test-token"
    settings.MAX_BOT_API_URL = "https://max.test"
    calls = []

    def post(url, payload, **kwargs):
        calls.append((url, payload, kwargs))
        return {"message": {"body": {"mid": "max-42"}}}

    monkeypatch.setattr(transports, "_post_json", post)
    assert transports.channel_status()["max"]["configured"] is True
    result = transports.send_message("max", "chat_id:-123", subject="Заказ", body="Изменён")
    assert result.external_id == "max-42"
    assert calls == [
        (
            "https://max.test/messages?chat_id=-123",
            {"text": "Заказ\n\nИзменён"},
            {"headers": {"Authorization": "test-token"}},
        )
    ]
    with pytest.raises(transports.PermanentTransportError):
        transports.send_message("max", "@invalid", body="Не уйдёт")


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_workflow_save_has_one_winner(admin_client, tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections
    from rest_framework.test import APIClient

    config = admin_client.get(WORKFLOW).json()
    access = admin_client._tokens["access"]
    barrier = Barrier(2)

    def save():
        close_old_connections()
        try:
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
            barrier.wait(timeout=10)
            return client.put(WORKFLOW, config, format="json").status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(save) for _ in range(2)]
        assert sorted(f.result(timeout=20) for f in futures) == [200, 409]
    assert WorkspaceSetting.objects.filter(tenant=tenant, namespace="order-workflow", owner=None).count() == 1
