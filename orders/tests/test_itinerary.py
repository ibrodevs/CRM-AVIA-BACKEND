import pytest
from django.utils import timezone

from accounts.models import Role, RolePermission, UserRole
from common.audit import audit
from conftest import auth_client, make_user
from crm.models import Person
from documents.models import Document
from orders.models import Order, OrderParticipant, Route, RoutePoint
from services.models import OrderService

pytestmark = pytest.mark.django_db


def setup_order(tenant, user):
    person = Person.objects.create(tenant=tenant, surname="Маршрут", given_name="Иван")
    order = Order.objects.create(tenant=tenant, operator=user, client_person=person, number="ORD-ITINERARY")
    route = Route.objects.create(tenant=tenant, order=order)
    for i, code in enumerate(["FRU", "IST"], 1):
        RoutePoint.objects.create(tenant=tenant, route=route, sequence=i, location_code=code)
    OrderParticipant.objects.create(tenant=tenant, order=order, person=person)
    OrderService.objects.create(tenant=tenant, order=order, kind="avia", title="Перелёт", client_total="100.00", currency="USD", starts_at=timezone.now(), ends_at=timezone.now())
    Document.objects.create(tenant=tenant, order=order, kind="voucher", title="Ваучер")
    Document.objects.create(tenant=tenant, order=order, kind="passport", title="Закрытый документ", is_confidential=True)
    audit("order.route_changed", tenant_id=tenant.pk, resource=order, actor=user)
    return order


def test_itinerary_contains_all_sections_and_a_scoped_history(admin_client, admin_user, tenant, other_tenant):
    order = setup_order(tenant, admin_user)
    response = admin_client.get(f"/api/v1/orders/{order.pk}/itinerary/")
    assert response.status_code == 200, response.content
    data = response.json()
    assert [point["location_code"] for point in data["route"]["points"]] == ["FRU", "IST"]
    assert len(data["participants"]) == 1 and len(data["services"]) == 1
    assert data["starts_at"] is not None and data["ends_at"] is not None
    assert len(data["documents"]) == 2
    assert data["finance"]["services_total"] == [{"amount": "100.00", "currency": "USD"}]
    audit("order.route_changed", tenant_id=other_tenant.pk, resource_type="Order", resource_id=str(order.pk))
    history = admin_client.get(f"/api/v1/orders/{order.pk}/itinerary/history/").json()
    assert history["count"] == 1
    assert history["results"][0]["action"] == "order.route_changed"


def test_itinerary_does_not_grant_finance_documents_or_foreign_order_access(tenant, admin_client, other_tenant):
    reader = make_user(tenant, "itinerary-reader@test.local")
    role = Role.objects.create(tenant=tenant, code="route_reader", name="Читатель маршрута")
    RolePermission.objects.create(role=role, permission_code="orders.view")
    UserRole.objects.create(user=reader, role=role)
    order = setup_order(tenant, reader)
    client = auth_client(reader)
    response = client.get(f"/api/v1/orders/{order.pk}/itinerary/")
    assert response.status_code == 200, response.content
    data = response.json()
    assert data["finance"] is None and data["documents"] == []
    assert data["services"][0]["client_total"] is None
    foreign_person = Person.objects.create(tenant=other_tenant, surname="Чужой", given_name="Клиент")
    foreign = Order.objects.create(tenant=other_tenant, number="ORD-FOREIGN", client_person=foreign_person)
    assert client.get(f"/api/v1/orders/{foreign.pk}/itinerary/").status_code == 404
    assert client.get(f"/api/v1/orders/{foreign.pk}/itinerary/history/").status_code == 404
