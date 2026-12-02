import pytest

from common.audit import audit
from common.models import AuditEvent

pytestmark = pytest.mark.django_db


def test_audit_is_read_only_scoped_and_searchable(admin_client, tenant, other_tenant, admin_user, operator_client):
    entry = audit("crm.person_merged", actor=admin_user, resource_type="Person", resource_id="source-id", tenant_id=tenant.pk, after={"password": "private", "target": "target-id"})
    audit("crm.person_merged", resource_type="Person", resource_id="foreign-id", tenant_id=other_tenant.pk)
    response = admin_client.get("/api/v1/audit-events/", {"q": "merged"})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [str(entry.pk)]
    assert response.json()["results"][0]["after"]["password"] == "[REDACTED]"
    assert operator_client.get("/api/v1/audit-events/").status_code == 403
    for method in (admin_client.post, admin_client.patch, admin_client.delete):
        assert method("/api/v1/audit-events/", {}).status_code == 405
    assert AuditEvent.objects.filter(pk=entry.pk).exists()
    assert admin_client.get("/api/v1/audit-events/", {"from": "invalid"}).status_code == 400
