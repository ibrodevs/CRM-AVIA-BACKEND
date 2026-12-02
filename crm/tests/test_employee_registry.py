import pytest
from django.utils import timezone

from conftest import auth_client, make_user
from crm.models import Company, Employee, Person
from orders.models import Order, OrderParticipant
from services.models import OrderService

pytestmark = pytest.mark.django_db


def test_employee_registry_is_searchable_paginated_and_tenant_scoped(admin_client, tenant, other_tenant):
    company = Company.objects.create(tenant=tenant, legal_name="Компания Альфа")
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван", phone="+996555000001")
    employee = Employee.objects.create(tenant=tenant, company=company, person=person, position="Инженер")
    foreign_company = Company.objects.create(tenant=other_tenant, legal_name="Чужая")
    foreign_person = Person.objects.create(tenant=other_tenant, surname="Иванов", given_name="Иван")
    foreign = Employee.objects.create(tenant=other_tenant, company=foreign_company, person=foreign_person)
    response = admin_client.get("/api/v1/employees/", {"q": "Инженер", "company": str(company.pk), "page_size": 1})
    assert response.status_code == 200, response.content
    assert response.json()["count"] == 1
    assert response.json()["results"][0]["id"] == str(employee.pk)
    assert admin_client.get("/api/v1/employees/", {"q": "Иванов Иван"}).json()["count"] == 1
    assert admin_client.get(f"/api/v1/employees/{employee.pk}/").json()["company_name"] == "Компания Альфа"
    assert admin_client.get(f"/api/v1/employees/{foreign.pk}/").status_code == 404
    assert admin_client.get("/api/v1/employees/", {"company": "invalid"}).status_code == 400
    assert admin_client.get("/api/v1/employees/", {"ordering": "password"}).status_code == 400
    employee.archived_at = timezone.now()
    employee.save()
    assert admin_client.get("/api/v1/employees/").json()["count"] == 0


def test_employee_trip_history_uses_person_id_and_respects_order_visibility(operator_client, operator_user, admin_user, tenant):
    company = Company.objects.create(tenant=tenant, legal_name="Компания")
    person = Person.objects.create(tenant=tenant, surname="Тёзка", given_name="Иван")
    other = Person.objects.create(tenant=tenant, surname="Тёзка", given_name="Иван")
    employee = Employee.objects.create(tenant=tenant, company=company, person=person)
    order = Order.objects.create(tenant=tenant, number="ORD-EMP", client_person=person, operator=operator_user)
    OrderParticipant.objects.create(tenant=tenant, order=order, person=person)
    OrderService.objects.create(tenant=tenant, order=order, kind="avia", title="Билет", starts_at=timezone.now(), ends_at=timezone.now())
    Order.objects.create(tenant=tenant, number="ORD-NAMESAKE", client_person=other, operator=operator_user)
    Order.objects.create(tenant=tenant, number="ORD-HIDDEN", client_person=person, operator=admin_user)
    response = operator_client.get(f"/api/v1/employees/{employee.pk}/orders/")
    assert response.status_code == 200, response.content
    assert [row["id"] for row in response.json()["results"]] == [str(order.pk)]
    assert response.json()["results"][0]["trip_starts_at"] is not None
    client = auth_client(make_user(tenant, "employee-no-role@test.local"))
    assert client.get("/api/v1/employees/").status_code == 403
