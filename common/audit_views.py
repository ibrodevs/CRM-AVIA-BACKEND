from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from rest_framework import serializers
from rest_framework.generics import GenericAPIView

from accounts.permissions import require
from common.models import AuditEvent
from common.pagination import DefaultPagination


class AuditEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()
    resource_label = serializers.SerializerMethodField()

    class Meta:
        model = AuditEvent
        fields = ["id", "actor", "actor_name", "occurred_at", "action", "resource_type", "resource_id", "resource_label", "reason", "request_id", "before", "after"]
        read_only_fields = fields

    def get_actor_name(self, obj) -> str:
        return (obj.actor.get_full_name() or obj.actor.email) if obj.actor_id else "Система"

    def get_resource_label(self, obj):
        from crm.models import Company, Person
        from offers.models import Proposal
        from orders.models import Order
        from services.models import OrderService
        models = {"Order": Order, "OrderService": OrderService, "Proposal": Proposal, "Company": Company, "Person": Person}
        model = models.get(obj.resource_type)
        if not model:
            return ""
        try:
            row = model.objects.filter(pk=obj.resource_id, tenant_id=obj.tenant_id).first()
        except (ValueError, DjangoValidationError, serializers.ValidationError):
            return ""
        if not row:
            return ""
        if isinstance(row, OrderService):
            return f"{row.order.number} — {row.title}"
        if isinstance(row, Person):
            return " ".join(filter(None, [row.surname, row.given_name, row.middle_name]))
        return getattr(row, "number", "") or getattr(row, "legal_name", "")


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
