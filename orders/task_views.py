import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework import status as http
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.audit import audit
from common.errors import ApiError
from common.locking import check_version
from common.outbox import emit_event
from common.pagination import DefaultPagination
from orders.models import OrderTask
from orders.selectors import orders_visible_to
from orders.serializers import OrderTaskSerializer


class OrderTaskDetailView(APIView):
    permission_classes = [require("orders.view")]

    def _task(self, request, order_id, task_id):
        task = OrderTask.objects.filter(
            tenant_id=request.user.tenant_id, order_id=order_id, pk=task_id, archived_at__isnull=True,
        ).filter(Q(order__in=orders_visible_to(request.user)) | Q(assignee=request.user) | Q(coexecutors=request.user)).select_related("order", "assignee").distinct().first()
        if task is None:
            raise ApiError(code="NOT_FOUND", message="Задача не найдена", status_code=404)
        return task.order, task

    def get(self, request, order_id, task_id):
        _, task = self._task(request, order_id, task_id)
        return Response(OrderTaskSerializer(task, context={"request": request}).data)

    @transaction.atomic
    def patch(self, request, order_id, task_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)

        order, task = self._task(request, order_id, task_id)
        task = OrderTask.objects.select_for_update().get(pk=task.pk)
        if "version" in request.data:
            check_version(task, request.data["version"])
        serializer = OrderTaskSerializer(task, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        next_status = serializer.validated_data.get("status", task.status)
        completed_at = task.completed_at
        if next_status == "completed" and task.status != "completed":
            completed_at = timezone.now()
        elif next_status != "completed":
            completed_at = None
        before = json.loads(json.dumps(OrderTaskSerializer(task).data, cls=DjangoJSONEncoder))
        previous_assignee = task.assignee_id
        previous_collaborators = set(task.coexecutors.values_list("id", flat=True))
        task = serializer.save(updated_by=request.user, completed_at=completed_at, version=task.version + 1)
        if task.assignee_id and task.assignee_id != previous_assignee:
            emit_event("task.assigned", task, audience_user=task.assignee)
        for collaborator in task.coexecutors.exclude(pk__in=previous_collaborators):
            emit_event("task.assigned", task, audience_user=collaborator)
        emit_event("order.updated", order, payload={"action": "task_updated", "task_id": str(task.id)}, audience_user=task.assignee)
        audit("order.task_updated", actor=request.user, resource=order, request=request)
        audit("task.updated", actor=request.user, resource=task, request=request, before=before, after=json.loads(json.dumps(OrderTaskSerializer(task).data, cls=DjangoJSONEncoder)))
        return Response(OrderTaskSerializer(task, context={"request": request}).data)

    def delete(self, request, order_id, task_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)

        order, task = self._task(request, order_id, task_id)
        task_id_value = str(task.id)
        task.archived_at = timezone.now()
        task.version += 1
        task.updated_by = request.user
        task.save(update_fields=["archived_at", "version", "updated_by", "updated_at"])
        audit("task.archived", actor=request.user, resource=task, request=request)
        emit_event("order.updated", order, payload={"action": "task_deleted", "task_id": task_id_value})
        audit("order.task_deleted", actor=request.user, resource=order, request=request)
        return Response(status=http.HTTP_204_NO_CONTENT)


class TaskListCreateView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination
    serializer_class = OrderTaskSerializer

    def get(self, request):
        qs = OrderTask.objects.filter(
            tenant_id=request.user.tenant_id, archived_at__isnull=True,
            order__archived_at__isnull=True,
        ).filter(Q(order__in=orders_visible_to(request.user)) | Q(assignee=request.user) | Q(coexecutors=request.user)).select_related("order", "assignee")
        params = request.query_params
        if query := params.get("q", "").strip():
            qs = qs.filter(Q(title__icontains=query) | Q(description__icontains=query) | Q(order__number__icontains=query))
        for field in ("status", "priority", "order", "assignee"):
            if value := params.get(field):
                if field in ("order", "assignee"):
                    value = serializers.UUIDField().run_validation(value)
                qs = qs.filter(**{field: value})
        if params.get("mine") == "true":
            qs = qs.filter(Q(assignee=request.user) | Q(coexecutors=request.user))
        if params.get("overdue") == "true":
            qs = qs.filter(status__in=["open", "in_progress"], due_at__lt=timezone.now())
        ordering = params.get("ordering", "due_at")
        if ordering not in {"due_at", "-due_at", "created_at", "-created_at", "title", "-title", "status", "-status"}:
            raise serializers.ValidationError({"ordering": "Недопустимое поле сортировки"})
        sort = F(ordering.lstrip("-")).desc(nulls_last=True) if ordering.startswith("-") else F(ordering).asc(nulls_last=True)
        page = self.paginate_queryset(qs.distinct().order_by(sort, "id"))
        return self.get_paginated_response(OrderTaskSerializer(page, many=True).data)

    @transaction.atomic
    def post(self, request):
        from orders.card_views import OrderTaskCollectionView

        order_id = serializers.UUIDField().run_validation(request.data.get("order"))
        return OrderTaskCollectionView().post(request, order_id)
