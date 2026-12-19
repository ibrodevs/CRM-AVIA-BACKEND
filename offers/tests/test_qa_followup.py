from datetime import date

import pytest

from common.audit import audit
from crm.models import ClientProfile, Company, Employee, Person
from offers.tests.test_proposals import order  # noqa: F401
from orders.models import Order, Route, RoutePoint

pytestmark = pytest.mark.django_db


def test_order_context_is_seeded_once_and_later_order_changes_do_not_rewrite_draft(admin_client, order):  # noqa: F811
    row = Order.objects.get(pk=order["id"])
    row.planned_start = date(2027, 1, 12)
    row.planned_end = date(2027, 1, 15)
    row.save()
    route = Route.objects.create(tenant=row.tenant, order=row)
    RoutePoint.objects.create(
        tenant=row.tenant, route=route, sequence=1, location_code="SVO", location_name="Москва"
    )
    RoutePoint.objects.create(
        tenant=row.tenant, route=route, sequence=2, location_code="IST", location_name="Стамбул"
    )
    response = admin_client.post(
        "/api/v1/proposals/", {"order": str(row.pk), "currency": "RUB"}, format="json"
    )
    assert response.status_code == 201
    path = f"/api/v1/proposals/{response.json()['id']}/workspace/"
    draft = admin_client.get(path).json()["draft"]
    assert draft["recipient"] and draft["route"] == "Москва → Стамбул"
    assert draft["travel_start"] == "2027-01-12" and draft["travel_end"] == "2027-01-15"
    row.planned_start = date(2027, 2, 1)
    row.save()
    assert admin_client.get(path).json()["draft"] == draft


def test_search_rejects_unaccompanied_infants_before_enqueuing(admin_client):
    response = admin_client.post(
        "/api/v1/services/search/",
        {
            "kind": "avia",
            "criteria": {
                "passengers": 3,
                "passenger_types": {
                    "adults": 1,
                    "children": 0,
                    "infants_without_seat": 2,
                    "infants_with_seat": 0,
                },
            },
        },
        format="json",
    )
    assert response.status_code == 400, response.content


def test_employee_attachment_reuses_person_and_does_not_create_a_client_profile(
    admin_client, admin_user, tenant
):
    person = Person.objects.create(tenant=tenant, surname="Тестов", given_name="Семён")
    company = Company.objects.create(tenant=tenant, legal_name="Тестовая компания")
    before = (Person.objects.count(), ClientProfile.objects.count())
    response = admin_client.post(
        f"/api/v1/companies/{company.pk}/employees/", {"person": str(person.pk)}, format="json"
    )
    assert response.status_code == 201, response.content
    assert response.json()["person"] == str(person.pk)
    assert (Person.objects.count(), ClientProfile.objects.count()) == before
    assert Employee.objects.filter(company=company, person=person).count() == 1


def test_order_history_includes_linked_services_and_proposals_not_unrelated_events(
    admin_client, order, tenant, admin_user  # noqa: F811
):  # noqa: F811
    from offers.models import Proposal
    from services.models import OrderService

    row = Order.objects.get(pk=order["id"])
    service = OrderService.objects.create(
        tenant=tenant,
        order=row,
        kind="other",
        title="Проверка даты и поставщика",
        starts_at="2027-01-12T10:00:00Z",
    )
    proposal = Proposal.objects.create(tenant=tenant, order=row, number="KP-HISTORY", currency="RUB")
    audit("services.created", actor=admin_user, resource=service, tenant_id=tenant.pk)
    audit("offers.proposal_created", actor=admin_user, resource=proposal, tenant_id=tenant.pk)
    audit("crm.person_updated", actor=admin_user, resource=row.client_person, tenant_id=tenant.pk)
    rows = admin_client.get(f"/api/v1/orders/{row.pk}/itinerary/history/").json()["results"]
    assert {"services.created", "offers.proposal_created"} <= {item["action"] for item in rows}
    assert "crm.person_updated" not in {item["action"] for item in rows}


def test_audit_invalid_or_foreign_resource_has_no_label(admin_user, tenant, other_tenant):
    from common.audit_views import AuditEventSerializer
    from common.models import AuditEvent

    person = Person.objects.create(tenant=other_tenant, surname="Чужой", given_name="Клиент")
    for resource_id in ("not-a-uuid", str(person.pk)):
        event = AuditEvent(
            tenant=tenant,
            actor=admin_user,
            resource_type="Person",
            resource_id=resource_id,
            action="crm.person_updated",
        )
        assert AuditEventSerializer(event).data["resource_label"] == ""
