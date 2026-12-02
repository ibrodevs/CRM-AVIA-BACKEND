from django.db import transaction
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import require
from common.audit import audit
from common.errors import VersionConflictError
from common.models import WorkspaceSetting
from common.outbox import emit_event
from orders.workflow import NAMESPACE, validate_workflow, workflow_for
from tenancy.models import Organization


class OrderWorkflowView(APIView):
    def get_permissions(self):
        return (
            [require("settings.manage")()]
            if self.request.method == "PUT"
            else [require("orders.view", "settings.manage")()]
        )

    def get(self, request):
        return Response(workflow_for(request.user.tenant_id))

    @transaction.atomic
    def put(self, request):
        # The settings row does not exist on first save. Serialize by tenant
        # before get_or_create, whose nullable owner is not a unique DB key.
        Organization.objects.select_for_update().get(pk=request.user.tenant_id)
        value = validate_workflow(request.data, request.user.tenant_id)
        expected = serializers.IntegerField(min_value=0).run_validation(request.data.get("version"))
        row, created = WorkspaceSetting.objects.select_for_update().get_or_create(
            tenant_id=request.user.tenant_id,
            owner=None,
            namespace=NAMESPACE,
            defaults={"value": value, "created_by": request.user},
        )
        if expected != (0 if created else row.version):
            raise VersionConflictError(current_version=row.version)
        if not created:
            row.value = value
            row.version += 1
            row.updated_by = request.user
            row.save(update_fields=["value", "version", "updated_by", "updated_at"])
        audit("orders.workflow_updated", actor=request.user, resource=row, request=request)
        emit_event("workspace.setting_updated", row, payload={"namespace": NAMESPACE})
        return Response(workflow_for(request.user.tenant_id))
