"""Registry query counts must remain bounded as a page grows."""

from uuid import UUID

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from common.drafts import pending_sources, source_is_pending
from common.models import WorkspaceDraft
from communications.models import ChatThread, Message, ThreadParticipant
from communications.views import ThreadSerializer, thread_summaries
from crm.entity_metrics import (
    customer_metrics,
    customer_metrics_batch,
    supplier_metrics,
    supplier_metrics_batch,
)
from crm.models import ClientProfile, Company, Employee, Person
from finance.models import FinancialObligation
from offers.models import Proposal, ProposalPublication, ProposalWorkspace
from orders.models import Order, OrderParticipant
from services.models import OrderService, ServicePassenger
from suppliers.models import Supplier

pytestmark = pytest.mark.django_db


def add_records(tenant, user, index):
    person = Person.objects.create(tenant=tenant, surname=f"Person {index}")
    company = Company.objects.create(tenant=tenant, legal_name=f"Company {index}")
    ClientProfile.objects.create(tenant=tenant, person=person)
    Employee.objects.create(tenant=tenant, person=person, company=company)
    supplier = Supplier.objects.create(tenant=tenant, name=f"Supplier {index}")
    order = Order.objects.create(tenant=tenant, number=f"PERF-{index}", client_person=person)
    participant = OrderParticipant.objects.create(tenant=tenant, order=order, person=person)
    service = OrderService.objects.create(tenant=tenant, order=order, supplier=supplier, kind="avia", responsible=user)
    ServicePassenger.objects.create(tenant=tenant, service=service, participant=participant)
    proposal = Proposal.objects.create(tenant=tenant, number=f"PERF-{index}", created_by=user)
    ProposalWorkspace.objects.create(proposal=proposal, draft={"title": f"Draft {index}"})
    thread = ChatThread.objects.create(tenant=tenant, order=order, type="internal")
    ThreadParticipant.objects.create(tenant=tenant, thread=thread, user=user)
    Message.objects.create(tenant=tenant, thread=thread, body=f"Message {index}")


@pytest.mark.parametrize("path", ["clients", "companies", "employees", "suppliers", "services", "proposals", "chat/threads", "work-drafts"])
def test_registry_query_count_does_not_grow_per_row(path, tenant, admin_user):
    def measure():
        client = APIClient()
        client.force_authenticate(User.objects.get(pk=admin_user.pk))
        # Draft discovery may create missing registry rows. Measure steady reads.
        response = client.get(f"/api/v1/{path}/")
        assert response.status_code == 200
        with CaptureQueriesContext(connection) as queries:
            response = client.get(f"/api/v1/{path}/")
            assert response.status_code == 200
            response.render()
        return len(queries), len(response.json()["results"])

    add_records(tenant, admin_user, 0)
    small, small_count = measure()
    for index in range(1, 10):
        add_records(tenant, admin_user, index)
    large, large_count = measure()
    assert small_count == 1 and large_count == 10
    assert large <= small + 2, (path, small, large)


def test_batch_metrics_preserve_currency_archive_and_tenant_boundaries(tenant, other_tenant, admin_user):
    add_records(tenant, admin_user, 0)
    order = Order.objects.get(tenant=tenant)
    supplier = Supplier.objects.get(tenant=tenant)
    for currency, status, total in [("USD", "issued", 100), ("RUB", "issued", 200), ("USD", "cancelled", 999)]:
        OrderService.objects.create(tenant=tenant, order=order, supplier=supplier, currency=currency, status=status, client_total=total)
    FinancialObligation.objects.create(tenant=tenant, order=order, direction="client_receivable", currency="USD", original_amount=70, paid_amount=20, status="partial")
    foreign_person = Person.objects.create(tenant=other_tenant, surname="Foreign")
    foreign_order = Order.objects.create(tenant=other_tenant, number="FOREIGN", client_person=foreign_person)
    OrderService.objects.create(tenant=other_tenant, order=foreign_order, currency="USD", client_total=9999)
    company = Company.objects.get(tenant=tenant)
    for field, ident in [("client_person", order.client_person_id), ("client_company", company.pk)]:
        batch = customer_metrics_batch(tenant.pk, field, [ident, foreign_person.pk])
        assert batch[ident] == customer_metrics(tenant.pk, **{field: ident})
        assert batch[foreign_person.pk] == {"orders": 0, "spent": {}, "debt": {}}
    assert customer_metrics_batch(tenant.pk, "client_person", [order.client_person_id])[order.client_person_id]["debt"] == {"USD": "50.00"}
    assert supplier_metrics_batch(tenant.pk, [supplier.pk])[supplier.pk] == supplier_metrics(supplier)


def test_thread_batches_match_original_unread_pin_archive_and_deleted_rules(tenant, admin_user, operator_user):
    thread = ChatThread.objects.create(tenant=tenant, type="internal")
    first = Message.objects.create(id=UUID(int=100), tenant=tenant, thread=thread, author_user=operator_user, body="Read")
    ThreadParticipant.objects.create(tenant=tenant, thread=thread, user=admin_user, last_read_message=first, is_pinned=True, is_archived=True)
    Message.objects.create(id=UUID(int=200), tenant=tenant, thread=thread, author_user=operator_user, body="Unread")
    latest = Message.objects.create(id=UUID(int=300), tenant=tenant, thread=thread, author_user=admin_user, body="Own message")
    Message.objects.create(id=UUID(int=400), tenant=tenant, thread=thread, body="Deleted", deleted_at=timezone.now())
    absent = ChatThread.objects.create(tenant=tenant, type="internal")
    Message.objects.create(tenant=tenant, thread=absent, body="No membership")
    request = type("Request", (), {"user": admin_user})()
    original = ThreadSerializer([thread, absent], many=True, context={"request": request}).data
    batched = ThreadSerializer([thread, absent], many=True, context={"request": request, "thread_summaries": thread_summaries([thread, absent], admin_user)}).data
    assert batched == original
    assert batched[0]["unread_count"] == 1
    assert batched[0]["last_message"]["id"] == str(latest.pk)
    assert batched[1]["unread_count"] == 0


def test_pending_batch_reads_current_revision_and_live_source_state(tenant, admin_user):
    proposal = Proposal.objects.create(tenant=tenant, number="PENDING", created_by=admin_user)
    workspace = ProposalWorkspace.objects.create(proposal=proposal, draft={"title": "Current"}, revision=2)
    ProposalPublication.objects.create(workspace=workspace, revision=1, payload={"title": "Old"})
    row = WorkspaceDraft.objects.create(tenant=tenant, owner=admin_user, responsible=admin_user, key=f"kp/{proposal.pk}", source="proposal", meta={"status": "unsent"})
    assert pending_sources([row])[row.pk] is source_is_pending(row) is True
    ProposalPublication.objects.create(workspace=workspace, revision=2, payload=workspace.draft)
    assert pending_sources([row])[row.pk] is source_is_pending(row) is False
    proposal.archived_at = timezone.now()
    proposal.save()
    assert pending_sources([row])[row.pk] is False


def test_registry_does_not_load_large_form_records_but_detail_preserves_them(tenant, admin_user):
    records = [{"scope": "editor", "fields": {"content": "x" * 2_000_000}}]
    row = WorkspaceDraft.objects.create(
        tenant=tenant, owner=admin_user, responsible=admin_user, key="large-local-form", source="local",
        meta={"status": "unsent", "title": "Large draft"}, records=records,
    )
    client = APIClient()
    client.force_authenticate(admin_user)
    with CaptureQueriesContext(connection) as queries:
        response = client.get("/api/v1/work-drafts/")
    assert response.status_code == 200
    assert response.json()["results"][0]["id"] == str(row.pk)
    assert len(response.content) < 2000
    assert not any('"common_workspacedraft"."records"' in query["sql"] for query in queries)
    detail = client.get(f"/api/v1/work-drafts/{row.pk}/")
    assert detail.status_code == 200 and detail.json()["records"] == records


def test_proposal_registry_services_have_stable_order_and_do_not_bump_version(tenant, admin_user):
    proposal = Proposal.objects.create(tenant=tenant, number="STABLE", created_by=admin_user)
    ProposalWorkspace.objects.create(proposal=proposal, draft={"groups": [{"options": [{"kind": "rail"}, {"kind": "avia"}]}]})
    client = APIClient()
    client.force_authenticate(admin_user)
    first = client.get("/api/v1/work-drafts/").json()["results"][0]
    second = client.get("/api/v1/work-drafts/").json()["results"][0]
    assert first["services"] == second["services"] == ["avia", "rail"]
    assert first["version"] == second["version"]
