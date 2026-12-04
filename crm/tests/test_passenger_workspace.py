from datetime import timedelta

import pytest
from django.utils import timezone

from crm.models import LoyaltyCard, Person, PersonDocument

pytestmark = pytest.mark.django_db


def test_roster_indicators_and_preferences_without_document_numbers(admin_client, tenant):
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван")
    PersonDocument.objects.create(
        tenant=tenant,
        person=person,
        type="foreign_passport",
        number="SECRET123",
        expires_at=timezone.localdate() - timedelta(days=1),
    )
    LoyaltyCard.objects.create(tenant=tenant, person=person, program_type="rail", provider="РЖД", number="12")
    response = admin_client.get("/api/v1/persons/")
    row = next(row for row in response.json()["results"] if row["id"] == str(person.pk))
    assert row["document_summary"] == {"total": 1, "valid": 0, "expired": 1}
    assert row["loyalty_count"] == 1
    assert "SECRET123" not in response.content.decode()
    patch = admin_client.patch(
        f"/api/v1/persons/{person.pk}/", {"travel_preferences": {"seat": "Окно"}}, format="json"
    )
    assert patch.status_code == 200
    person.refresh_from_db()
    assert person.travel_preferences == {"seat": "Окно"}
    assert (
        admin_client.patch(
            f"/api/v1/persons/{person.pk}/", {"travel_preferences": {"seat": ["invalid"]}}, format="json"
        ).status_code
        == 400
    )


def test_edit_and_archive_document_preserves_identity_and_old_other_records(admin_client, tenant):
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван")
    doc = PersonDocument.objects.create(tenant=tenant, person=person, type="foreign_passport", number="AB123")
    url = f"/api/v1/persons/{person.pk}/documents/{doc.pk}/"
    assert admin_client.patch(url, {"number": "AB456"}, format="json").status_code == 200
    doc.refresh_from_db()
    assert doc.number == "AB456"
    assert admin_client.patch(url, {"status": "archived"}, format="json").status_code == 200
    doc.refresh_from_db()
    assert doc.archived_at is not None
    assert admin_client.get(f"/api/v1/persons/{person.pk}/documents/").json() == []
    assert PersonDocument.objects.filter(pk=doc.pk).exists()


def test_document_edit_checks_person_tenant_and_uniqueness(admin_client, tenant, other_tenant):
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван")
    other = Person.objects.create(tenant=other_tenant, surname="Секрет", given_name="Другой")
    private = PersonDocument.objects.create(
        tenant=other_tenant, person=other, type="id_card", number="PRIVATE"
    )
    assert (
        admin_client.patch(
            f"/api/v1/persons/{person.pk}/documents/{private.pk}/", {"number": "LEAK"}, format="json"
        ).status_code
        == 404
    )
    one = PersonDocument.objects.create(tenant=tenant, person=person, type="id_card", number="ONE")
    two = PersonDocument.objects.create(tenant=tenant, person=person, type="id_card", number="TWO")
    assert (
        admin_client.patch(
            f"/api/v1/persons/{person.pk}/documents/{two.pk}/", {"number": one.number}, format="json"
        ).status_code
        == 409
    )
    two.refresh_from_db()
    assert two.number == "TWO"


def test_loyalty_edit_and_archive_remain_person_scoped(admin_client, tenant):
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван")
    other = Person.objects.create(tenant=tenant, surname="Другой", given_name="Иван")
    card = LoyaltyCard.objects.create(
        tenant=tenant, person=person, program_type="airline", provider="S7", number="123"
    )
    assert (
        admin_client.patch(
            f"/api/v1/persons/{other.pk}/loyalty-cards/{card.pk}/",
            {"metadata": {"level": "Gold"}},
            format="json",
        ).status_code
        == 404
    )
    url = f"/api/v1/persons/{person.pk}/loyalty-cards/{card.pk}/"
    assert admin_client.patch(url, {"metadata": {"level": "Gold"}}, format="json").status_code == 200
    assert admin_client.patch(url, {"status": "archived"}, format="json").status_code == 200
    assert admin_client.get(f"/api/v1/persons/{person.pk}/loyalty-cards/").json() == []


def test_used_document_cannot_rewrite_order_history(admin_client, tenant):
    from orders.models import Order, OrderParticipant

    person = Person.objects.create(tenant=tenant, surname="История", given_name="Иван")
    document = PersonDocument.objects.create(
        tenant=tenant, person=person, type="foreign_passport", number="OLD123"
    )
    order = Order.objects.create(tenant=tenant, number="ORD-HISTORY", client_person=person)
    OrderParticipant.objects.create(tenant=tenant, order=order, person=person, booking_document=document)
    response = admin_client.patch(
        f"/api/v1/persons/{person.pk}/documents/{document.pk}/", {"number": "NEW456"}, format="json"
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_IN_USE"
    document.refresh_from_db()
    assert document.number == "OLD123"


def test_policy_specificity_uses_live_company_department_category_and_individual_rules(tenant):
    from crm.models import Company, Department, Employee
    from crm.passenger_policy import employee_policy
    from travel_policy.models import TravelPolicy

    company = Company.objects.create(tenant=tenant, legal_name="Тестовая компания")
    person = Person.objects.create(tenant=tenant, surname="Иванов", given_name="Иван")
    common = TravelPolicy.objects.create(
        tenant=tenant, company=company, name="Общая", scopes=[{"scope": "Вся компания"}]
    )
    dep_policy = TravelPolicy.objects.create(
        tenant=tenant, company=company, name="Отдел", scopes=[{"scope": "Подразделение", "value": "Продажи"}]
    )
    parent = Department.objects.create(tenant=tenant, company=company, name="Продажи")
    child = Department.objects.create(tenant=tenant, company=company, name="Регион", parent=parent)
    employee = Employee.objects.create(
        tenant=tenant, company=company, person=person, department=child, category="Руководство"
    )
    assert employee_policy(employee)[0].pk == dep_policy.pk
    category = TravelPolicy.objects.create(
        tenant=tenant,
        company=company,
        name="Категория",
        scopes=[{"scope": "Категория сотрудника", "value": "Руководство"}],
    )
    assert employee_policy(employee)[0].pk == category.pk
    individual = TravelPolicy.objects.create(
        tenant=tenant,
        company=company,
        name="Индивидуальная",
        scopes=[{"scope": "Сотрудник", "value": str(person.pk)}],
    )
    assert employee_policy(employee)[0].pk == individual.pk
    individual.effective_to = timezone.localdate() - timedelta(days=1)
    individual.save()
    assert employee_policy(employee)[0].pk == category.pk
    employee.category = ""
    employee.department = None
    employee.save()
    assert employee_policy(employee)[0].pk == common.pk


def test_document_number_search_is_tenant_scoped_and_returns_no_numbers(admin_client, tenant, other_tenant):
    person = Person.objects.create(tenant=tenant, surname="Номер", given_name="Паспорт")
    other = Person.objects.create(tenant=other_tenant, surname="Чужой", given_name="Паспорт")
    for owner in (person, other):
        PersonDocument.objects.create(
            tenant=owner.tenant, person=owner, type="foreign_passport", number="AB123456"
        )
    response = admin_client.get("/api/v1/persons/", {"q": "ab 123456"})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [str(person.pk)]
    assert "AB123456" not in response.content.decode()
