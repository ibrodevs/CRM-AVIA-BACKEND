from django.db.models import Max, Min, Q
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from accounts.permissions import require
from common.errors import ApiError
from common.pagination import DefaultPagination
from crm.models import Employee
from crm.serializers import EmployeeSerializer
from orders.selectors import orders_visible_to
from orders.serializers import OrderListSerializer


class EmployeeRegistrySerializer(EmployeeSerializer):
    company = serializers.UUIDField(source="company_id", read_only=True)
    company_name = serializers.SerializerMethodField()
    department_name = serializers.CharField(source="department.name", read_only=True, default="")

    class Meta(EmployeeSerializer.Meta):
        fields = [*EmployeeSerializer.Meta.fields, "company", "company_name", "department_name", "version"]
        read_only_fields = fields

    def get_company_name(self, obj) -> str:
        return str(obj.company)


def employees_for(user):
    return Employee.objects.filter(
        tenant_id=user.tenant_id, archived_at__isnull=True,
        company__archived_at__isnull=True, person__archived_at__isnull=True,
    ).select_related("person", "company", "department").prefetch_related("person__documents", "person__loyalty_cards")


def employee_for(user, employee_id):
    employee = employees_for(user).filter(pk=employee_id).first()
    if employee is None:
        raise ApiError(code="NOT_FOUND", message="Сотрудник не найден", status_code=404)
    return employee


class EmployeeListView(GenericAPIView):
    permission_classes = [require("crm.view")]
    pagination_class = DefaultPagination
    serializer_class = EmployeeRegistrySerializer

    def get(self, request):
        qs = employees_for(request.user)
        params = request.query_params
        for q in params.get("q", "").split():
            qs = qs.filter(
                Q(person__surname__icontains=q) | Q(person__given_name__icontains=q)
                | Q(person__middle_name__icontains=q) | Q(person__email__icontains=q)
                | Q(person__phone__icontains=q) | Q(company__legal_name__icontains=q)
                | Q(company__short_name__icontains=q) | Q(position__icontains=q)
                | Q(personnel_number__icontains=q)
            )
        for field in ("company", "department"):
            if value := params.get(field):
                qs = qs.filter(**{field: serializers.UUIDField().run_validation(value)})
        if status := params.get("status"):
            qs = qs.filter(status=status)
        ordering = params.get("ordering", "name")
        fields = {"name": "person__surname", "company": "company__legal_name", "position": "position", "created_at": "created_at"}
        if ordering.lstrip("-") not in fields:
            raise serializers.ValidationError({"ordering": "Недопустимое поле сортировки"})
        sort = ("-" if ordering.startswith("-") else "") + fields[ordering.lstrip("-")]
        page = self.paginate_queryset(qs.order_by(sort, "person__given_name", "id"))
        from crm.models import Department
        from travel_policy.models import TravelPolicy
        contexts = {employee.company_id: ([], {}) for employee in page}
        if contexts:
            for policy in TravelPolicy.objects.filter(
                tenant_id=request.user.tenant_id, company_id__in=contexts, archived_at__isnull=True, is_active=True
            ).order_by("-updated_at", "-id"):
                contexts[policy.company_id][0].append(policy)
            for department in Department.objects.filter(
                tenant_id=request.user.tenant_id, company_id__in=contexts, archived_at__isnull=True
            ):
                contexts[department.company_id][1][department.pk] = department
        return self.get_paginated_response(self.get_serializer(
            page, many=True, context={**self.get_serializer_context(), "passenger_company_contexts": contexts}
        ).data)


class EmployeeDetailView(GenericAPIView):
    permission_classes = [require("crm.view")]
    serializer_class = EmployeeRegistrySerializer

    def get(self, request, employee_id):
        return Response(self.get_serializer(employee_for(request.user, employee_id)).data)


class EmployeeTripSerializer(OrderListSerializer):
    trip_starts_at = serializers.DateTimeField(read_only=True)
    trip_ends_at = serializers.DateTimeField(read_only=True)

    class Meta(OrderListSerializer.Meta):
        fields = [*OrderListSerializer.Meta.fields, "trip_starts_at", "trip_ends_at"]


class EmployeeOrdersView(GenericAPIView):
    permission_classes = [require("crm.view"), require("orders.view")]
    pagination_class = DefaultPagination
    serializer_class = EmployeeTripSerializer

    def get(self, request, employee_id):
        employee = employee_for(request.user, employee_id)
        qs = orders_visible_to(request.user).filter(archived_at__isnull=True).filter(
            Q(client_person_id=employee.person_id)
            | Q(participants__person_id=employee.person_id, participants__status="active")
        ).annotate(
            trip_starts_at=Min("services__starts_at", filter=Q(services__archived_at__isnull=True)),
            trip_ends_at=Max("services__ends_at", filter=Q(services__archived_at__isnull=True)),
        ).distinct().select_related("client_person", "client_company", "operator").prefetch_related("services")
        page = self.paginate_queryset(qs.order_by("-created_at", "id"))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)
