import pytest

from common.models import WorkspaceSetting
from conftest import auth_client, make_user

pytestmark = pytest.mark.django_db


def test_personal_filters_are_available_without_admin_or_order_permissions(tenant):
    user = make_user(tenant, "filters-only@test.local")
    client = auth_client(user)
    path = "/api/v1/workspace-settings/registry-filters-clients/"
    assert client.get(path).json()["version"] == 0
    assert client.patch(path, {"value": {"items": []}}).status_code == 400
    assert client.get(path).json()["version"] == 0
    response = client.patch(path, {"version": 0, "value": {"items": [{"name": "VIP", "filters": {"status": "vip", "mine": False}}]}})
    assert response.status_code == 200, response.content
    assert response.json()["version"] == 1
    assert client.get(path).json()["value"]["items"][0]["name"] == "VIP"
    assert client.patch(path + "?scope=tenant", {"version": 0, "value": {}}).status_code == 403
    assert client.get("/api/v1/workspace-settings/service-cards/").status_code == 403


def test_filter_updates_detect_conflicts_and_isolate_users_and_sections(tenant, other_tenant, admin_client):
    path = "/api/v1/workspace-settings/registry-filters-orders/"
    body = {"version": 0, "value": {"items": [{"name": "Мои", "filters": {"assignment": "mine"}}]}}
    assert admin_client.patch(path, body).status_code == 200
    assert admin_client.patch(path, body).status_code == 409
    assert admin_client.get(path).json()["value"] == body["value"]
    for org in (tenant, other_tenant):
        client = auth_client(make_user(org, f"filters-{org.pk}@test.local"))
        assert client.get(path).json()["value"] == {}
    assert admin_client.get("/api/v1/workspace-settings/registry-filters-companies/").json()["value"] == {}
    assert admin_client.patch(path, {"version": 1, "value": {"items": []}}).json()["version"] == 2
    assert WorkspaceSetting.objects.filter(namespace="registry-filters-orders").count() == 1
