import json

from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import OrgUnit
from accounts.permissions import has_permission
from common.audit import audit
from common.errors import ApiError
from common.locking import check_version
from common.models import SavedFilter


def department_for(user):
    return (
        OrgUnit.objects.filter(pk=user.org_unit_id, tenant_id=user.tenant_id, status="approved").first()
        if user.org_unit_id
        else None
    )


def can_manage(user, scope, department_id=None):
    if scope == "personal":
        return True
    if has_permission(user, "settings.manage"):
        return True
    if scope == "tenant":
        return has_permission(user, "filters.manage_organization")
    department = department_for(user)
    return bool(
        department and department.pk == department_id and has_permission(user, "filters.manage_department")
    )


def visible_filters(user):
    qs = SavedFilter.objects.filter(tenant_id=user.tenant_id, archived_at__isnull=True)
    condition = Q(scope="personal", owner=user) | Q(scope="tenant")
    if has_permission(user, "settings.manage"):
        condition |= Q(scope="department")
    elif department := department_for(user):
        condition |= Q(scope="department", department=department)
    return qs.filter(condition).select_related("department")


def serialize(row, user):
    return {
        "id": str(row.pk),
        "name": row.name,
        "namespace": row.namespace,
        "scope": row.scope,
        "department": row.department_id,
        "department_name": row.department.name if row.department_id else "",
        "filters": row.filters,
        "version": row.version,
        "can_manage": (row.scope != "personal" or row.owner_id == user.pk)
        and can_manage(user, row.scope, row.department_id),
    }


class FilterInput(serializers.Serializer):
    namespace = serializers.SlugField(max_length=100)
    name = serializers.CharField(max_length=100)
    scope = serializers.ChoiceField(choices=["personal", "department", "tenant"])
    department = serializers.IntegerField(required=False, allow_null=True)
    filters = serializers.JSONField()

    def validate_filters(self, value):
        if not isinstance(value, dict) or len(json.dumps(value)) > 100000:
            raise serializers.ValidationError("Ожидается объект условий размером до 100 КБ")
        return value


class SavedFilterListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        namespace = serializers.SlugField(max_length=100).run_validation(
            request.query_params.get("namespace")
        )
        department = department_for(request.user)
        departments = (
            OrgUnit.objects.filter(tenant_id=request.user.tenant_id, status="approved")
            if has_permission(request.user, "settings.manage")
            else OrgUnit.objects.filter(pk=department.pk)
            if department
            else OrgUnit.objects.none()
        )
        return Response(
            {
                "items": [
                    serialize(row, request.user)
                    for row in visible_filters(request.user)
                    .filter(namespace=namespace)
                    .order_by("scope", "name", "id")
                ],
                "permissions": {
                    "department": bool(department and can_manage(request.user, "department", department.pk))
                    or has_permission(request.user, "settings.manage"),
                    "tenant": can_manage(request.user, "tenant"),
                },
                "departments": [{"id": d.pk, "name": d.name} for d in departments.order_by("name")],
                "department": department.pk if department else None,
            }
        )

    @transaction.atomic
    def post(self, request):
        serializer = FilterInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        department_id = data.pop("department", None)
        scope = data["scope"]
        if scope == "department":
            if not OrgUnit.objects.filter(
                pk=department_id, tenant_id=request.user.tenant_id, status="approved"
            ).exists():
                raise serializers.ValidationError(
                    {"department": "Выберите согласованный отдел своей организации"}
                )
        elif department_id is not None:
            raise serializers.ValidationError({"department": "Отдел указывается только для фильтра отдела"})
        if not can_manage(request.user, scope, department_id):
            raise ApiError(
                code="PERMISSION_DENIED", message="Нет права на управление общими фильтрами", status_code=403
            )
        try:
            with transaction.atomic():
                row = SavedFilter.objects.create(
                    **data,
                    tenant_id=request.user.tenant_id,
                    owner=request.user if scope == "personal" else None,
                    department_id=department_id,
                    created_by=request.user,
                )
        except IntegrityError as exc:
            raise ApiError(
                code="FILTER_EXISTS",
                message="Фильтр с таким названием уже есть в выбранной области",
                status_code=409,
            ) from exc
        audit("filters.created", actor=request.user, resource=row, request=request)
        return Response(serialize(row, request.user), status=201)


class SavedFilterDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, filter_id):
        row = self._row(request, filter_id)
        check_version(row, request.data.get("version"))
        # Sharing is explicit at creation
        # updating conditions cannot silently
        # publish a personal filter or move a department filter to another team.
        if any(key in request.data for key in ("scope", "owner", "department", "namespace")):
            raise serializers.ValidationError(
                "Область сохранённого фильтра не изменяется. Создайте отдельный набор."
            )
        if "name" in request.data:
            row.name = serializers.CharField(max_length=100).run_validation(request.data["name"])
        if "filters" in request.data:
            row.filters = FilterInput().validate_filters(request.data["filters"])
        row.version += 1
        row.updated_by = request.user
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError as exc:
            raise ApiError(
                code="FILTER_EXISTS", message="Фильтр с таким названием уже есть", status_code=409
            ) from exc
        audit("filters.updated", actor=request.user, resource=row, request=request)
        return Response(serialize(row, request.user))

    @transaction.atomic
    def delete(self, request, filter_id):
        row = self._row(request, filter_id)
        check_version(row, request.data.get("version"))
        audit("filters.deleted", actor=request.user, resource=row, request=request)
        row.delete()
        return Response(status=204)

    def _row(self, request, filter_id):
        row = visible_filters(request.user).select_for_update(of=("self",)).filter(pk=filter_id).first()
        if not row:
            raise ApiError(code="NOT_FOUND", message="Фильтр не найден", status_code=404)
        if not can_manage(request.user, row.scope, row.department_id):
            raise ApiError(
                code="PERMISSION_DENIED", message="Нет права изменять этот фильтр", status_code=403
            )
        return row
