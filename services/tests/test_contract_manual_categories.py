import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from crm.models import Person
from suppliers.models import Supplier

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("kind", ["avia", "rail", "hotel", "transfer", "bus", "insurance", "visa", "other"])
def test_contract_category_manual_flow_without_external_supplier_calls(admin_client, tenant, kind):
    person = Person.objects.create(tenant=tenant, surname="Приёмка", given_name="Пассажир")
    supplier = Supplier.objects.create(tenant=tenant, name=f"Локальный {kind}", service_kinds=[kind])
    response = admin_client.post(
        "/api/v1/orders/", {"request_type": "individual", "client_person": str(person.pk)}, format="json"
    )
    assert response.status_code == 201, response.content
    order = response.json()
    response = admin_client.post(
        f"/api/v1/orders/{order['id']}/services/",
        {
            "kind": kind,
            "title": f"Услуга {kind}",
            "supplier": str(supplier.pk),
            "currency": "USD",
            "client_total": "125.50",
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    service = response.json()
    response = admin_client.patch(
        f"/api/v1/services/{service['id']}/",
        {"version": service["version"], "title": f"Изменена {kind}"},
        format="json",
    )
    assert response.status_code == 200, response.content
    doc = admin_client.post(
        "/api/v1/documents/",
        {
            "document": json.dumps(
                {"title": "Документ услуги", "kind": "other", "order": order["id"], "service": service["id"]}
            ),
            "file": SimpleUploadedFile(
                "check.pdf", b"%PDF contract attachment", content_type="application/pdf"
            ),
        },
        format="multipart",
    )
    assert doc.status_code == 201, doc.content
    downloaded = admin_client.get(f"/api/v1/documents/{doc.json()['id']}/download/")
    assert downloaded.status_code == 200
    assert b"".join(downloaded.streaming_content) == b"%PDF contract attachment"
    itinerary = admin_client.get(f"/api/v1/orders/{order['id']}/itinerary/").json()
    assert itinerary["services"][0]["title"] == f"Изменена {kind}"
    assert itinerary["services"][0]["supplier_name"] == supplier.name
    assert itinerary["documents"][0]["id"] == doc.json()["id"]
    assert itinerary["finance"]["services_total"] == [{"amount": "125.50", "currency": "USD"}]
    services_response = admin_client.get("/api/v1/services/", {"kind": kind})
    assert services_response.status_code == 200, services_response.content
    assert services_response.json()["count"] == 1
