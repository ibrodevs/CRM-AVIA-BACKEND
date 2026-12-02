import pytest

from common.models import AuditEvent
from crm.models import ClientProfile, Company, Employee, Person
from documents.models import Document
from orders.models import Order

pytestmark = pytest.mark.django_db


def make_people(tenant):
    source = Person.objects.create(tenant=tenant, surname="Дубликат", given_name="Иван", phone="+996555000001", notes="Важное примечание")
    target = Person.objects.create(tenant=tenant, surname="Основной", given_name="Иван", email="ivan@test.local")
    for person in (source, target):
        ClientProfile.objects.create(tenant=tenant, person=person)
    return source, target


def test_merge_transfers_history_documents_and_archives_source(admin_client, tenant, admin_user):
    source, target = make_people(tenant)
    order = Order.objects.create(tenant=tenant, number="ORD-MERGE", client_person=source, operator=admin_user)
    doc = Document.objects.create(tenant=tenant, person=source, title="Паспорт", kind="passport")
    response = admin_client.post(f"/api/v1/persons/{source.pk}/merge/", {"target": str(target.pk), "version": 1, "target_version": 1})
    assert response.status_code == 200, response.content
    source.refresh_from_db()
    target.refresh_from_db()
    order.refresh_from_db()
    doc.refresh_from_db()
    assert source.archived_at is not None and source.status == "merged"
    assert order.client_person_id == target.pk and doc.person_id == target.pk
    assert target.phone == source.phone and target.email == "ivan@test.local"
    assert "Важное примечание" in target.notes
    assert ClientProfile.objects.filter(person=source, archived_at__isnull=True).count() == 0
    assert AuditEvent.objects.filter(action="crm.person_merged", resource_id=str(target.pk)).count() == 1


def test_merge_conflicting_memberships_rolls_back_every_change(admin_client, tenant, admin_user):
    source, target = make_people(tenant)
    company = Company.objects.create(tenant=tenant, legal_name="Компания")
    for person in (source, target):
        Employee.objects.create(tenant=tenant, company=company, person=person)
    order = Order.objects.create(tenant=tenant, number="ORD-CONFLICT", client_person=source, operator=admin_user)
    response = admin_client.post(f"/api/v1/persons/{source.pk}/merge/", {"target": str(target.pk), "version": 1, "target_version": 1})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MERGE_CONFLICT"
    source.refresh_from_db()
    target.refresh_from_db()
    order.refresh_from_db()
    assert source.archived_at is None and not target.phone
    assert order.client_person_id == source.pk


def test_merge_rejects_stale_versions_and_other_tenants(admin_client, tenant, other_tenant):
    source, target = make_people(tenant)
    url = f"/api/v1/persons/{source.pk}/merge/"
    assert admin_client.post(url, {"target": str(target.pk), "version": 0, "target_version": 1}).status_code == 409
    foreign = Person.objects.create(tenant=other_tenant, surname="Чужой", given_name="Иван")
    assert admin_client.post(url, {"target": str(foreign.pk), "version": 1, "target_version": 1}).status_code == 404
