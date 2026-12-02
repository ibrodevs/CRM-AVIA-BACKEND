from django.db import transaction
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import require
from common.audit import audit
from common.errors import ApiError


class UserOrderAccessView(APIView):
    permission_classes = [require("users.manage")]

    @transaction.atomic
    def put(self, request, user_id):
        user = User.objects.select_for_update().filter(pk=user_id, tenant_id=request.user.tenant_id).first()
        if not user:
            raise ApiError(code="NOT_FOUND", message="Пользователь не найден", status_code=404)
        scope = serializers.ChoiceField(choices=["own", "department", "tenant"]).run_validation(
            request.data.get("order_visibility")
        )
        if scope == "department" and (
            not user.org_unit_id
            or user.org_unit.status != "approved"
            or user.org_unit.tenant_id != request.user.tenant_id
        ):
            raise serializers.ValidationError(
                {"order_visibility": "Сначала назначьте сотрудника в согласованное подразделение"}
            )
        before = user.order_visibility
        user.order_visibility = scope
        user.save(update_fields=["order_visibility"])
        audit(
            "users.order_visibility_changed",
            actor=request.user,
            resource=user,
            request=request,
            before={"order_visibility": before},
            after={"order_visibility": scope},
        )
        return Response({"id": str(user.pk), "order_visibility": scope})
