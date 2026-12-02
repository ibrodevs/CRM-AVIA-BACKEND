import pytest

from crm.models import Person
from orders.models import OrderStatusHistory

pytestmark = pytest.mark.django_db


def test_contract_statuses_have_a_complete_recorded_workflow(admin_client, tenant):
    person = Person.objects.create(tenant=tenant, surname="Маршрут", given_name="Тест")
    order = admin_client.post("/api/v1/orders/", {"client_person": str(person.pk), "request_type": "individual"}).json()
    for target in ["in_progress", "awaiting_information", "awaiting_supplier", "proposal_prepared", "client_approved", "booked"]:
        response = admin_client.post(f"/api/v1/orders/{order['id']}/transition/", {"target_status": target, "version": order["version"]})
        assert response.status_code == 200, response.content
        order = response.json()
        assert order["status"] == target
    assert OrderStatusHistory.objects.filter(order_id=order["id"]).count() == 7
