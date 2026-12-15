import csv
import hashlib
import io

from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from rest_framework import status as http
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.audit import audit
from common.errors import ApiError
from common.pagination import DefaultPagination
from crm.models import (
    ClientProfile,
    Company,
    CompanyContact,
    Contract,
    Department,
    Employee,
    FeeTemplate,
    LoyaltyCard,
    Person,
    PersonDocument,
    SettlementProfile,
)
from crm.serializers import (
    AgreementSerializer,
    ClientProfileSerializer,
    CompanySerializer,
    ContractSerializer,
    DepartmentSerializer,
    EmployeeSerializer,
    FeeTemplateSerializer,
    LoyaltyCardSerializer,
    PersonDocumentSerializer,
    PersonSerializer,
    SettlementProfileSerializer,
)


def _spreadsheet_rows(upload):
    """Return normalized dictionaries from a UTF-8 CSV or XLSX upload."""
    filename = (upload.name or "").lower()
    if upload.size > 5 * 1024 * 1024:
        raise ApiError(code="FILE_TOO_LARGE", message="Файл больше 5 МБ", status_code=400)
    if filename.endswith(".csv"):
        try:
            text = upload.read().decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ApiError(code="INVALID_FILE", message="CSV должен быть в UTF-8", status_code=400) from error
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;")
        except csv.Error:
            dialect = csv.excel
        return list(csv.DictReader(io.StringIO(text), dialect=dialect))
    if filename.endswith(".xlsx"):
        from openpyxl import load_workbook

        try:
            sheet = load_workbook(upload, read_only=True, data_only=True).active
        except Exception as error:
            raise ApiError(code="INVALID_FILE", message="Не удалось прочитать XLSX", status_code=400) from error
        values = list(sheet.iter_rows(values_only=True))
        if not values:
            return []
        headers = [str(value or "").strip() for value in values[0]]
        return [dict(zip(headers, row, strict=False)) for row in values[1:] if any(value not in (None, "") for value in row)]
    raise ApiError(code="UNSUPPORTED_FILE", message="Поддерживаются только CSV и XLSX", status_code=400)


def _row_value(row, *names):
    normalized = {str(key).strip().lower(): value for key, value in row.items()}
    for name in names:
        value = normalized.get(name.lower())
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _tenant_qs(model, request):
    return model.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True)


def find_person_duplicates(request, data: dict) -> list[Person]:
    """Вероятные дубли: нормализованные ФИО+ДР, телефон/email, документ (ТЗ §6.4)."""
    qs = _tenant_qs(Person, request)
    conditions = Q()
    surname = str(data.get("surname", "")).strip().lower()
    given = str(data.get("given_name", "")).strip().lower()
    if surname and given and data.get("birth_date"):
        conditions |= Q(surname__iexact=surname, given_name__iexact=given, birth_date=data["birth_date"])
    if phone := str(data.get("phone", "")).strip():
        conditions |= Q(phone=phone)
    if email := str(data.get("email", "")).strip():
        conditions |= Q(email__iexact=email)
    if not conditions:
        return []
    return list(qs.filter(conditions)[:10])


class PersonListCreateView(GenericAPIView):
    permission_classes = [require("crm.view")]
    pagination_class = DefaultPagination
    serializer_class = PersonSerializer

    def get(self, request):
        qs = _tenant_qs(Person, request).prefetch_related("documents", "loyalty_cards").order_by("surname", "given_name")
        params = request.query_params
        if q := params.get("q", "").strip():
            names = Q()
            for term in q.split():
                names &= (Q(surname__icontains=term) | Q(given_name__icontains=term) | Q(middle_name__icontains=term)
                          | Q(latin_surname__icontains=term) | Q(latin_given_name__icontains=term) | Q(latin_middle_name__icontains=term)
                          | Q(phone__icontains=term) | Q(secondary_phone__icontains=term) | Q(email__icontains=term))
            if has_permission(request.user, "crm.view_person_documents"):
                digest = hashlib.sha256(q.replace(" ", "").upper().encode()).hexdigest()
                document_people = PersonDocument.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True, number_hash=digest).values("person_id")
                names |= Q(pk__in=document_people)
            qs = qs.filter(names)
        if city := params.get("city"):
            qs = qs.filter(city__iexact=city)
        if person_status := params.get("status"):
            qs = qs.filter(status=person_status)
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(PersonSerializer(page, many=True).data)

    @transaction.atomic
    def post(self, request):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        serializer = PersonSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        duplicates = find_person_duplicates(request, serializer.validated_data)
        if duplicates and not request.data.get("force_create"):
            raise ApiError(
                code="POSSIBLE_DUPLICATE",
                message="Найдены вероятные дубли лица",
                details={
                    "candidates": PersonSerializer(duplicates, many=True).data,
                    "hint": "Передайте force_create=true и reason (требуется право)",
                },
                status_code=409,
            )
        if duplicates and request.data.get("force_create"):
            if not has_permission(request.user, "crm.force_create_duplicate"):
                raise ApiError(
                    code="PERMISSION_DENIED",
                    message="Нет права создавать при возможном дубле",
                    status_code=403,
                )
            if not request.data.get("reason"):
                raise ApiError(
                    code="REASON_REQUIRED", message="Принудительное создание требует причины", status_code=400
                )

        person = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user)
        _save_client_documents(request, person, request.data.get("documents", []))
        audit(
            "crm.person_created",
            actor=request.user,
            resource=person,
            request=request,
            reason=str(request.data.get("reason", "")),
        )
        return Response(PersonSerializer(person).data, status=http.HTTP_201_CREATED)


class PersonDetailView(APIView):
    permission_classes = [require("crm.view")]

    def _get(self, request, person_id) -> Person:
        person = _tenant_qs(Person, request).filter(pk=person_id).first()
        if person is None:
            raise ApiError(code="NOT_FOUND", message="Лицо не найдено", status_code=404)
        return person

    def get(self, request, person_id):
        return Response(PersonSerializer(self._get(request, person_id)).data)

    @transaction.atomic
    def patch(self, request, person_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        person = self._get(request, person_id)
        serializer = PersonSerializer(person, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user, version=person.version + 1)
        if "documents" in request.data:
            _save_client_documents(request, person, request.data["documents"])
        audit("crm.person_updated", actor=request.user, resource=person, request=request)
        return Response(serializer.data)


class PersonDocumentsView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, person_id):
        documents = PersonDocument.objects.filter(
            person_id=person_id, tenant_id=request.user.tenant_id, archived_at__isnull=True
        )
        return Response(PersonDocumentSerializer(documents, many=True, context={"request": request}).data)

    @transaction.atomic
    def post(self, request, person_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        person = _tenant_qs(Person, request).filter(pk=person_id).first()
        if person is None:
            raise ApiError(code="NOT_FOUND", message="Лицо не найдено", status_code=404)
        serializer = PersonDocumentSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)

        normalized = str(serializer.validated_data["number"]).replace(" ", "").upper()
        number_hash = hashlib.sha256(normalized.encode()).hexdigest()
        existing = PersonDocument.objects.filter(
            tenant_id=request.user.tenant_id,
            type=serializer.validated_data["type"],
            issuing_country=serializer.validated_data.get("issuing_country", ""),
            number_hash=number_hash,
            archived_at__isnull=True,
        ).first()
        if existing is not None:
            raise ApiError(
                code="DUPLICATE_DOCUMENT",
                message="Документ с таким номером уже зарегистрирован",
                details={"person_id": str(existing.person_id)},
                status_code=409,
            )
        if request.data.get("person_data"):
            person_serializer = PersonSerializer(person, data=request.data["person_data"], partial=True)
            person_serializer.is_valid(raise_exception=True)
            person_serializer.save(updated_by=request.user, version=person.version + 1)
        document = serializer.save(tenant_id=request.user.tenant_id, person=person, created_by=request.user)
        audit(
            "crm.person_document_added",
            actor=request.user,
            resource=person,
            request=request,
            after={"type": document.type},
        )
        return Response(
            PersonDocumentSerializer(document, context={"request": request}).data,
            status=http.HTTP_201_CREATED,
        )


class PersonLoyaltyCardsView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, person_id):
        cards = LoyaltyCard.objects.filter(
            person_id=person_id, tenant_id=request.user.tenant_id, archived_at__isnull=True
        )
        return Response(LoyaltyCardSerializer(cards, many=True).data)

    def post(self, request, person_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        person = _tenant_qs(Person, request).filter(pk=person_id).first()
        if person is None:
            raise ApiError(code="NOT_FOUND", message="Лицо не найдено", status_code=404)
        serializer = LoyaltyCardSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        card = serializer.save(tenant_id=request.user.tenant_id, person=person, created_by=request.user)
        return Response(LoyaltyCardSerializer(card).data, status=http.HTTP_201_CREATED)


class ClientListCreateView(GenericAPIView):
    permission_classes = [require("crm.view")]
    pagination_class = DefaultPagination
    serializer_class = ClientProfileSerializer

    def get(self, request):
        qs = _tenant_qs(ClientProfile, request).select_related("person").prefetch_related("person__documents", "person__loyalty_cards")
        params = request.query_params
        if q := params.get("q", "").strip():
            qs = qs.filter(
                Q(person__surname__icontains=q)
                | Q(person__given_name__icontains=q)
                | Q(person__phone__icontains=q)
                | Q(person__email__icontains=q)
            )
        if client_status := params.get("status"):
            qs = qs.filter(status=client_status)
        if manager := params.get("manager"):
            qs = qs.filter(assigned_manager_id=manager)
        page = self.paginate_queryset(qs.order_by("person__surname"))
        from crm.entity_metrics import customer_metrics_batch
        metrics = customer_metrics_batch(request.user.tenant_id, "client_person", [row.person_id for row in page])
        return self.get_paginated_response(ClientProfileSerializer(page, many=True, context={"request": request, "customer_metrics": metrics}).data)

    def post(self, request):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        payload = request.data.copy()
        person_data = payload.pop("person_data", None)
        documents = payload.pop("documents", [])
        with transaction.atomic():
            if person_data is not None:
                person_serializer = PersonSerializer(data=person_data)
                person_serializer.is_valid(raise_exception=True)
                duplicates = find_person_duplicates(request, person_serializer.validated_data)
                if duplicates:
                    raise ApiError(
                        code="POSSIBLE_DUPLICATE",
                        message="Найдены вероятные дубли лица",
                        details={"candidates": PersonSerializer(duplicates, many=True).data},
                        status_code=409,
                    )
                person = person_serializer.save(
                    tenant_id=request.user.tenant_id, created_by=request.user
                )
                payload["person"] = str(person.id)
            serializer = ClientProfileSerializer(data=payload, context={"request": request})
            serializer.is_valid(raise_exception=True)
            profile = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user)
            _save_client_documents(request, profile.person, documents)
        audit("crm.client_created", actor=request.user, resource=profile, request=request)
        return Response(ClientProfileSerializer(profile, context={"request": request}).data, status=http.HTTP_201_CREATED)


class CompanyListCreateView(GenericAPIView):
    permission_classes = [require("crm.view")]
    pagination_class = DefaultPagination
    serializer_class = CompanySerializer

    def get(self, request):
        qs = _tenant_qs(Company, request).prefetch_related(Prefetch(
            "contacts", queryset=CompanyContact.objects.filter(
                archived_at__isnull=True, person__archived_at__isnull=True
            ).select_related("person"), to_attr="_list_contacts",
        )).order_by("legal_name")
        params = request.query_params
        if q := params.get("q", "").strip():
            qs = qs.filter(Q(legal_name__icontains=q) | Q(short_name__icontains=q) | Q(tax_id__icontains=q))
        if company_status := params.get("status"):
            qs = qs.filter(status=company_status)
        if manager := params.get("manager"):
            qs = qs.filter(assigned_manager_id=manager)
        page = self.paginate_queryset(qs.order_by("short_name", "legal_name", "id"))
        from crm.entity_metrics import customer_metrics_batch
        metrics = customer_metrics_batch(request.user.tenant_id, "client_company", [row.pk for row in page])
        for value in metrics.values():
            value.update(employees=0, contracts=[])
        for row in Employee.objects.filter(
            tenant_id=request.user.tenant_id, company_id__in=metrics, archived_at__isnull=True, status="active"
        ).values("company_id").annotate(total=Count("id")):
            metrics[row["company_id"]]["employees"] = row["total"]
        for company_id, number in Contract.objects.filter(
            tenant_id=request.user.tenant_id, company_id__in=metrics, archived_at__isnull=True
        ).values_list("company_id", "number"):
            metrics[company_id]["contracts"].append(number)
        return self.get_paginated_response(CompanySerializer(page, many=True, context={"request": request, "company_metrics": metrics}).data)

    def post(self, request):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        serializer = CompanySerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        if tax_id := serializer.validated_data.get("tax_id"):
            existing = _tenant_qs(Company, request).filter(tax_id=tax_id).first()
            if existing is not None:
                raise ApiError(
                    code="DUPLICATE_TAX_ID",
                    message="Компания с таким ИНН уже существует",
                    details={"company_id": str(existing.id)},
                    status_code=409,
                )
        company = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user)
        audit("crm.company_created", actor=request.user, resource=company, request=request)
        return Response(CompanySerializer(company, context={"request": request}).data, status=http.HTTP_201_CREATED)


def _get_company(request, company_id) -> Company:
    company = _tenant_qs(Company, request).filter(pk=company_id).first()
    if company is None:
        raise ApiError(code="NOT_FOUND", message="Компания не найдена", status_code=404)
    return company


class CompanyDetailView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, company_id):
        return Response(CompanySerializer(_get_company(request, company_id), context={"request": request}).data)

    def patch(self, request, company_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        serializer = CompanySerializer(company, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user, version=company.version + 1)
        audit("crm.company_updated", actor=request.user, resource=company, request=request)
        return Response(serializer.data)


class CompanyEmployeesView(GenericAPIView):
    permission_classes = [require("crm.view")]
    pagination_class = DefaultPagination

    def get(self, request, company_id):
        company = _get_company(request, company_id)
        qs = company.employees.filter(archived_at__isnull=True, person__archived_at__isnull=True).select_related("person").prefetch_related("person__documents", "person__loyalty_cards")
        if q := request.query_params.get("q", "").strip():
            qs = qs.filter(Q(person__surname__icontains=q) | Q(person__given_name__icontains=q))
        page = self.paginate_queryset(qs.order_by("person__surname", "person__given_name", "id"))
        return self.get_paginated_response(EmployeeSerializer(page, many=True).data)

    def post(self, request, company_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        serializer = EmployeeSerializer(
            data=request.data,
            context={"request": request, "tenant_id": request.user.tenant_id, "company": company},
        )
        serializer.is_valid(raise_exception=True)
        employee = serializer.save(tenant_id=request.user.tenant_id, company=company, created_by=request.user)
        audit("crm.employee_created", actor=request.user, resource=company, request=request)
        return Response(EmployeeSerializer(employee).data, status=http.HTTP_201_CREATED)


class CompanyEmployeesImportView(APIView):
    permission_classes = [require("crm.change")]

    def post(self, request, company_id):
        company = _get_company(request, company_id)
        upload = request.FILES.get("file")
        if upload is None:
            raise ApiError(code="VALIDATION_ERROR", message="Выберите файл", status_code=400)
        rows = _spreadsheet_rows(upload)
        if not rows:
            raise ApiError(code="EMPTY_FILE", message="В файле нет сотрудников", status_code=400)

        created = updated = 0
        errors = []
        with transaction.atomic():
            for index, row in enumerate(rows, start=2):
                full_name = _row_value(row, "full_name", "фио")
                surname = _row_value(row, "surname", "фамилия")
                given_name = _row_value(row, "given_name", "имя")
                middle_name = _row_value(row, "middle_name", "отчество")
                if full_name and not (surname and given_name):
                    parts = full_name.split()
                    surname = surname or (parts[0] if parts else "")
                    given_name = given_name or (parts[1] if len(parts) > 1 else "")
                    middle_name = middle_name or " ".join(parts[2:])
                if not surname or not given_name:
                    errors.append({"row": index, "message": "Нужны фамилия и имя"})
                    continue
                email = _row_value(row, "email", "e-mail", "почта")
                phone = _row_value(row, "phone", "телефон")
                person_qs = Person.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True)
                person = person_qs.filter(email__iexact=email).first() if email else None
                if person is None and phone:
                    person = person_qs.filter(phone=phone).first()
                person_created = person is None
                if person_created:
                    person = Person.objects.create(
                        tenant_id=request.user.tenant_id,
                        surname=surname,
                        given_name=given_name,
                        middle_name=middle_name,
                        email=email,
                        phone=phone,
                        created_by=request.user,
                    )
                department_name = _row_value(row, "department", "подразделение", "отдел")
                department = None
                if department_name:
                    department = company.departments.filter(
                        name__iexact=department_name, archived_at__isnull=True
                    ).first()
                    if department is None:
                        department = Department.objects.create(
                            tenant_id=request.user.tenant_id,
                            company=company,
                            name=department_name,
                            created_by=request.user,
                        )
                employee = company.employees.filter(person=person, archived_at__isnull=True).first()
                values = {
                    "department": department,
                    "position": _row_value(row, "position", "должность"),
                    "personnel_number": _row_value(row, "personnel_number", "табельный номер"),
                    "status": "active",
                }
                if employee is None:
                    Employee.objects.create(
                        tenant_id=request.user.tenant_id,
                        company=company,
                        person=person,
                        created_by=request.user,
                        **values,
                    )
                    created += 1
                else:
                    for field, value in values.items():
                        setattr(employee, field, value)
                    employee.updated_by = request.user
                    employee.version += 1
                    employee.save()
                    updated += 1

        if errors and not (created or updated):
            raise ApiError(
                code="IMPORT_VALIDATION_ERROR",
                message="Не удалось импортировать сотрудников",
                details={"rows": errors},
                status_code=400,
            )
        audit(
            "crm.employees_imported",
            actor=request.user,
            resource=company,
            request=request,
            after={"created": created, "updated": updated, "errors": len(errors)},
        )
        return Response({"created": created, "updated": updated, "errors": errors})


def _get_employee(request, company, employee_id) -> Employee:
    employee = company.employees.filter(pk=employee_id, archived_at__isnull=True).select_related("person").first()
    if employee is None:
        raise ApiError(code="NOT_FOUND", message="Сотрудник не найден", status_code=404)
    return employee


class CompanyEmployeeDetailView(APIView):
    permission_classes = [require("crm.view")]

    def patch(self, request, company_id, employee_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        employee = _get_employee(request, company, employee_id)
        serializer = EmployeeSerializer(
            employee,
            data=request.data,
            partial=True,
            context={"request": request, "tenant_id": request.user.tenant_id, "company": company},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user, version=employee.version + 1)
        audit("crm.employee_updated", actor=request.user, resource=company, request=request)
        return Response(serializer.data)

    def delete(self, request, company_id, employee_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        employee = _get_employee(request, company, employee_id)
        employee.archived_at = timezone.now()
        employee.status = "archived"
        employee.updated_by = request.user
        employee.version += 1
        employee.save(update_fields=["archived_at", "status", "updated_by", "version", "updated_at"])
        audit("crm.employee_archived", actor=request.user, resource=company, request=request)
        return Response(status=http.HTTP_204_NO_CONTENT)


class CompanyDepartmentsView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, company_id):
        company = _get_company(request, company_id)
        departments = company.departments.filter(archived_at__isnull=True)
        return Response(DepartmentSerializer(departments, many=True).data)

    def post(self, request, company_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        serializer = DepartmentSerializer(
            data=request.data,
            context={"request": request, "tenant_id": request.user.tenant_id, "company": company},
        )
        serializer.is_valid(raise_exception=True)
        department = serializer.save(
            tenant_id=request.user.tenant_id, company=company, created_by=request.user
        )
        audit("crm.department_created", actor=request.user, resource=company, request=request)
        return Response(DepartmentSerializer(department).data, status=http.HTTP_201_CREATED)


def _get_department(request, company, department_id) -> Department:
    department = company.departments.filter(pk=department_id, archived_at__isnull=True).first()
    if department is None:
        raise ApiError(code="NOT_FOUND", message="Отдел не найден", status_code=404)
    return department


class CompanyDepartmentDetailView(APIView):
    permission_classes = [require("crm.view")]

    def patch(self, request, company_id, department_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        department = _get_department(request, company, department_id)
        serializer = DepartmentSerializer(
            department,
            data=request.data,
            partial=True,
            context={"request": request, "tenant_id": request.user.tenant_id, "company": company},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user, version=department.version + 1)
        audit("crm.department_updated", actor=request.user, resource=company, request=request)
        return Response(serializer.data)

    def delete(self, request, company_id, department_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        department = _get_department(request, company, department_id)
        if company.employees.filter(department=department, archived_at__isnull=True).exists():
            raise ApiError(
                code="DEPARTMENT_HAS_EMPLOYEES",
                message="Нельзя удалить отдел, пока в нём есть сотрудники",
                status_code=409,
            )
        if department.children.filter(archived_at__isnull=True).exists():
            raise ApiError(
                code="DEPARTMENT_HAS_CHILDREN",
                message="Нельзя удалить отдел, пока у него есть дочерние отделы",
                status_code=409,
            )
        department.archived_at = timezone.now()
        department.updated_by = request.user
        department.version += 1
        department.save(update_fields=["archived_at", "updated_by", "version", "updated_at"])
        audit("crm.department_archived", actor=request.user, resource=company, request=request)
        return Response(status=http.HTTP_204_NO_CONTENT)


class CompanyContractsView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, company_id):
        company = _get_company(request, company_id)
        contracts = company.contracts.filter(archived_at__isnull=True).prefetch_related(
            "agreements__fee_rules"
        )
        return Response(ContractSerializer(contracts, many=True).data)

    def post(self, request, company_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        company = _get_company(request, company_id)
        serializer = ContractSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        contract = serializer.save(tenant_id=request.user.tenant_id, company=company, created_by=request.user)
        return Response(ContractSerializer(contract).data, status=http.HTTP_201_CREATED)


class ContractAgreementsView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, contract_id):
        contract = _tenant_qs(Contract, request).filter(pk=contract_id).first()
        if contract is None:
            raise ApiError(code="NOT_FOUND", message="Договор не найден", status_code=404)
        return Response(AgreementSerializer(contract.agreements.all(), many=True).data)

    def post(self, request, contract_id):
        if not has_permission(request.user, "crm.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права crm.change", status_code=403)
        contract = _tenant_qs(Contract, request).filter(pk=contract_id).first()
        if contract is None:
            raise ApiError(code="NOT_FOUND", message="Договор не найден", status_code=404)
        serializer = AgreementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        last = contract.agreements.order_by("-agreement_version").first()
        agreement = serializer.save(
            tenant_id=request.user.tenant_id,
            contract=contract,
            agreement_version=(last.agreement_version + 1) if last else 1,
            created_by=request.user,
        )
        return Response(AgreementSerializer(agreement).data, status=http.HTTP_201_CREATED)


class CompanySettlementView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request, company_id):
        company = _get_company(request, company_id)
        profile, _ = SettlementProfile.objects.get_or_create(
            company=company, defaults={"tenant_id": company.tenant_id}
        )
        return Response(SettlementProfileSerializer(profile).data)

    def patch(self, request, company_id):
        if not has_permission(request.user, "finance.view"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права finance.view", status_code=403)
        company = _get_company(request, company_id)
        profile, _ = SettlementProfile.objects.get_or_create(
            company=company, defaults={"tenant_id": company.tenant_id}
        )
        serializer = SettlementProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user)
        audit("crm.settlement_updated", actor=request.user, resource=company, request=request)
        return Response(serializer.data)


class FeeTemplateListCreateView(APIView):
    permission_classes = [require("crm.view")]

    def get(self, request):
        templates = _tenant_qs(FeeTemplate, request).prefetch_related("rules")
        return Response(FeeTemplateSerializer(templates, many=True).data)

    def post(self, request):
        if not has_permission(request.user, "settings.manage"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права settings.manage", status_code=403)
        serializer = FeeTemplateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        template = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user)
        from crm.models import FeeRule
        from crm.serializers import FeeRuleSerializer

        for rule in request.data.get("rules", []):
            rule_serializer = FeeRuleSerializer(data=rule)
            rule_serializer.is_valid(raise_exception=True)
            FeeRule.objects.create(
                tenant_id=request.user.tenant_id,
                template=template,
                created_by=request.user,
                **rule_serializer.validated_data,
            )
        template.refresh_from_db()
        return Response(FeeTemplateSerializer(template).data, status=http.HTTP_201_CREATED)


class ClientDetailView(APIView):
    permission_classes = [require("crm.change")]

    @transaction.atomic
    def patch(self, request, client_id):
        profile = _tenant_qs(ClientProfile, request).select_related("person").prefetch_related("person__documents", "person__loyalty_cards").filter(pk=client_id).first()
        if profile is None:
            raise ApiError(code="NOT_FOUND", message="Клиент не найден", status_code=404)
        data = request.data.copy()
        person_data = data.pop("person_data", None)
        if person_data is not None:
            person = PersonSerializer(profile.person, data=person_data, partial=True)
            person.is_valid(raise_exception=True)
            person.save(updated_by=request.user, version=profile.person.version + 1)
        allowed = {key: value for key, value in data.items() if key in {"status", "client_type", "source"}}
        serializer = ClientProfileSerializer(profile, data=allowed, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save(updated_by=request.user)
        if "documents" in data:
            _save_client_documents(request, profile.person, data["documents"])
        audit("crm.client_updated", actor=request.user, resource=profile, request=request)
        return Response(serializer.data)


def _save_client_documents(request, person, documents):
    if not isinstance(documents, list) or len(documents) > 100:
        raise ApiError(code="VALIDATION_ERROR", message="Некорректный список документов", status_code=400)
    for data in documents:
        if not isinstance(data, dict):
            raise ApiError(code="VALIDATION_ERROR", message="Некорректный документ", status_code=400)
        if data.get("id"):
            if not PersonDocument.objects.filter(pk=data["id"], person=person, tenant_id=request.user.tenant_id, archived_at__isnull=True).exists():
                raise ApiError(code="VALIDATION_ERROR", message="Документ недоступен", status_code=400)
            continue
        serializer = PersonDocumentSerializer(data=data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save(tenant_id=request.user.tenant_id, person=person, created_by=request.user)
