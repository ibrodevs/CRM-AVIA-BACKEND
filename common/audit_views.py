from django.db.models import Q
from rest_framework import serializers
from rest_framework.generics import GenericAPIView

from accounts.permissions import require
from common.models import AuditEvent
from common.pagination import DefaultPagination


class AuditEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = AuditEvent
        fields = ["id", "actor", "actor_name", "occurred_at", "action", "resource_type", "resource_id", "reason", "request_id", "before", "after"]
        read_only_fields = fields

    def get_actor_name(self, obj) -> str:
        return (obj.actor.get_full_name() or obj.actor.email) if obj.actor_id else "Система"


class AuditEventListView(GenericAPIView):
    permission_classes = [require("audit.view")]
    serializer_class = AuditEventSerializer
    pagination_class = DefaultPagination
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        qs = AuditEvent.objects.filter(tenant_id=request.user.tenant_id).select_related("actor")
        params = request.query_params
        if query := params.get("q", "").strip():
            qs = qs.filter(Q(action__icontains=query) | Q(resource_type__icontains=query) | Q(resource_id__icontains=query) | Q(reason__icontains=query) | Q(actor__email__icontains=query))
        for field in ("action", "resource_type", "resource_id", "actor"):
            if value := params.get(field):
                if field == "actor":
                    value = serializers.UUIDField().run_validation(value)
                qs = qs.filter(**{field: value})
        if value := params.get("from"):
            qs = qs.filter(occurred_at__gte=serializers.DateTimeField().run_validation(value))
        if value := params.get("to"):
            qs = qs.filter(occurred_at__lte=serializers.DateTimeField().run_validation(value))
        ordering = params.get("ordering", "-occurred_at")
        if ordering not in {"occurred_at", "-occurred_at", "action", "-action"}:
            raise serializers.ValidationError({"ordering": "Недопустимое поле сортировки"})
        page = self.paginate_queryset(qs.order_by(ordering, "id"))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)
