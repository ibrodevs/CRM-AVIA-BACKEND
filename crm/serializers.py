from rest_framework import serializers

from accounts.permissions import has_permission
from common.fields import mask_tail
from crm.models import (
    Agreement,
    ClientProfile,
    Company,
    CompanyContact,
    Contract,
    Department,
    Employee,
    FeeRule,
    FeeTemplate,
    LoyaltyCard,
    Person,
    PersonDocument,
    SettlementProfile,
)


class PersonSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    document_summary = serializers.SerializerMethodField()
    loyalty_count = serializers.SerializerMethodField()

    def get_document_summary(self, obj) -> dict[str, int]:
        from django.utils import timezone
        docs = [d for d in obj.documents.all() if not d.archived_at and d.status == "active"]
        today = timezone.localdate()
        return {"total": len(docs), "valid": sum(not d.expires_at or d.expires_at >= today for d in docs),
                "expired": sum(bool(d.expires_at and d.expires_at < today) for d in docs)}

    def get_loyalty_count(self, obj) -> int:
        return sum(not card.archived_at and card.status == "active" for card in obj.loyalty_cards.all())

    def validate_travel_preferences(self, value):
        allowed = {"airlines", "seat", "baggage", "meal", "cabin", "hotels", "rail", "notes"}
        if not isinstance(value, dict) or set(value) - allowed or any(not isinstance(v, str) or len(v) > 2000 for v in value.values()):
            raise serializers.ValidationError("Некорректные travel-предпочтения")
        return value


    class Meta:
        model = Person
        fields = [
            "id",
            "surname",
            "given_name",
            "middle_name",
            "full_name",
            "document_summary",
            "loyalty_count",
            "travel_preferences",
            "latin_surname",
            "latin_given_name",
            "latin_middle_name",
            "birth_date",
            "gender",
            "citizenship",
            "phone",
            "secondary_phone",
            "email",
            "city",
            "preferred_language",
            "preferred_channel",
            "status",
            "notes",
            "created_at",
            "version",
        ]
        read_only_fields = ["id", "created_at", "version"]


class PersonDocumentSerializer(serializers.ModelSerializer):
    number = serializers.CharField(write_only=True)
    number_masked = serializers.SerializerMethodField()

    class Meta:
        model = PersonDocument
        fields = [
            "id",
            "type",
            "number",
            "number_masked",
            "notes",
            "file",
            "series",
            "issued_at",
            "expires_at",
            "issuing_country",
            "issuing_authority",
            "nationality",
            "verified_at",
            "status",
            "created_at",
        ]
        read_only_fields = ["id", "verified_at", "created_at"]

    def validate_file(self, value):
        request = self.context.get("request")
        if value and (not request or value.tenant_id != request.user.tenant_id or value.archived_at):
            raise serializers.ValidationError("Файл недоступен")
        if value and not has_permission(request.user, "crm.view_person_documents"):
            raise serializers.ValidationError("Нет доступа к файлам личных документов")
        return value

    def get_number_masked(self, obj) -> str:
        request = self.context.get("request")

        if request and has_permission(request.user, "crm.view_person_documents"):
            return obj.number
        return mask_tail(obj.number)


class LoyaltyCardSerializer(serializers.ModelSerializer):
    class Meta:
        model = LoyaltyCard
        fields = [
            "id",
            "program_type",
            "provider",
            "number",
            "status",
            "auto_apply",
            "valid_until",
            "metadata",
        ]
        read_only_fields = ["id"]


class ClientProfileSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request:
            from accounts.permissions import has_permission
            if not has_permission(request.user, "finance.view") and isinstance(data.get("metrics"), dict):
                data["metrics"] = {key: value for key, value in data["metrics"].items() if key not in {"spent", "debt"}}
                data["metrics"]["financial_access"] = False
        return data

    def validate_person(self, value):
        request = self.context.get("request")
        if not request or value.tenant_id != request.user.tenant_id or value.archived_at:
            raise serializers.ValidationError("Клиент недоступен")
        return value

    def validate_assigned_manager(self, value):
        request = self.context.get("request")
        if value and (not request or value.tenant_id != request.user.tenant_id):
            raise serializers.ValidationError("Менеджер недоступен")
        return value

    metrics = serializers.SerializerMethodField()

    def get_metrics(self, obj) -> dict:
        from crm.entity_metrics import customer_metrics
        if "customer_metrics" in self.context:
            return self.context["customer_metrics"][obj.person_id]
        return customer_metrics(obj.tenant_id, client_person=obj.person_id)

    person_detail = PersonSerializer(source="person", read_only=True)

    class Meta:
        model = ClientProfile
        fields = [
            "id",
            "person",
            "person_detail",
            "metrics",
            "client_type",
            "status",
            "source",
            "assigned_manager",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class CompanySerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request:
            from accounts.permissions import has_permission
            if not has_permission(request.user, "finance.view") and isinstance(data.get("metrics"), dict):
                data["metrics"] = {key: value for key, value in data["metrics"].items() if key not in {"spent", "debt"}}
                data["metrics"]["financial_access"] = False
        return data

    contacts = serializers.SerializerMethodField()

    def get_contacts(self, obj) -> list[dict]:
        if hasattr(obj, "_list_contacts"):
            return [{"person_id": str(c.person_id), "name": c.person.full_name, "role": c.role, "is_primary": c.is_primary}
                    for c in obj._list_contacts]
        return [{"person_id":str(c.person_id),"name":c.person.full_name,"role":c.role,"is_primary":c.is_primary}
                for c in obj.contacts.filter(archived_at__isnull=True,person__archived_at__isnull=True).select_related("person")]

    metrics = serializers.SerializerMethodField()

    def get_metrics(self, obj) -> dict:
        from crm.entity_metrics import customer_metrics
        from crm.models import Contract, Employee
        if "company_metrics" in self.context:
            return self.context["company_metrics"][obj.pk]
        return {**customer_metrics(obj.tenant_id, client_company=obj.id), "employees": Employee.objects.filter(company=obj, tenant_id=obj.tenant_id, archived_at__isnull=True, status="active").count(), "contracts": list(Contract.objects.filter(company=obj, tenant_id=obj.tenant_id, archived_at__isnull=True).values_list("number", flat=True))}

    bank_account_masked = serializers.SerializerMethodField()
    bank_account = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = Company
        fields = [
            "id",
            "legal_name",
            "short_name",
            "type",
            "status",
            "tax_id",
            "okpo",
            "kpp",
            "ogrn",
            "vat_mode",
            "legal_address",
            "bank_name",
            "bank_account",
            "bank_account_masked",
            "metrics",
            "contacts",
            "director",
            "phone",
            "email",
            "requires_e_sign",
            "assigned_manager",
            "created_at",
            "version",
        ]
        read_only_fields = ["id", "created_at", "version"]

    def get_bank_account_masked(self, obj) -> str:
        return mask_tail(obj.bank_account or "")


class CompanyContactSerializer(serializers.ModelSerializer):
    person_detail = PersonSerializer(source="person", read_only=True)

    class Meta:
        model = CompanyContact
        fields = ["id", "person", "person_detail", "role", "is_primary"]
        read_only_fields = ["id"]


class DepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = ["id", "name", "parent", "travel_policy"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        company = self.context.get("company") or getattr(self.instance, "company", None)
        tenant_id = self.context.get("tenant_id")
        parent = attrs.get("parent") or getattr(self.instance, "parent", None)
        travel_policy = attrs.get("travel_policy") or getattr(self.instance, "travel_policy", None)
        fields = {}
        if parent and (parent.tenant_id != tenant_id or (company and parent.company_id != company.id)):
            fields["parent"] = ["Родительский отдел должен принадлежать этой компании"]
        if travel_policy and travel_policy.tenant_id != tenant_id:
            fields["travel_policy"] = ["Тревел-политика не найдена в текущей организации"]
        if fields:
            from common.errors import ApiError

            raise ApiError(
                code="VALIDATION_ERROR",
                message="Некорректные связи отдела",
                fields=fields,
                status_code=400,
            )
        return attrs


class EmployeeSerializer(serializers.ModelSerializer):
    policy_context = serializers.SerializerMethodField()

    def get_policy_context(self, obj) -> dict:
        from crm.passenger_policy import employee_policy_context
        from travel_policy.models import TravelPolicy
        if "passenger_company_contexts" in self.context:
            return employee_policy_context(obj, *self.context["passenger_company_contexts"][obj.company_id])
        cache = getattr(self, '_passenger_company_contexts', None)
        if cache is None:
            self._passenger_company_contexts = cache = {}
        if obj.company_id not in cache:
            cache[obj.company_id] = (list(TravelPolicy.objects.filter(tenant_id=obj.tenant_id,company_id=obj.company_id,archived_at__isnull=True,is_active=True).order_by('-updated_at','-id')),
                                     {d.pk:d for d in Department.objects.filter(company_id=obj.company_id,tenant_id=obj.tenant_id,archived_at__isnull=True)})
        return employee_policy_context(obj, *cache[obj.company_id])

    person_detail = PersonSerializer(source="person", read_only=True)

    class Meta:
        model = Employee
        fields = ["id", "person", "person_detail", "personnel_number", "category", "department", "position", "status", "policy_context"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        company = self.context.get("company") or getattr(self.instance, "company", None)
        tenant_id = self.context.get("tenant_id")
        person = attrs.get("person") or getattr(self.instance, "person", None)
        department = attrs.get("department") or getattr(self.instance, "department", None)
        fields = {}
        if person and person.tenant_id != tenant_id:
            fields["person"] = ["Лицо не найдено в текущей организации"]
        if department and (department.tenant_id != tenant_id or (company and department.company_id != company.id)):
            fields["department"] = ["Отдел должен принадлежать этой компании"]
        if fields:
            from common.errors import ApiError

            raise ApiError(
                code="VALIDATION_ERROR",
                message="Некорректные связи сотрудника",
                fields=fields,
                status_code=400,
            )
        return attrs


class FeeRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeeRule
        fields = ["id", "service_kind", "fee_kind", "calculation", "value", "currency", "description"]
        read_only_fields = ["id"]


class FeeTemplateSerializer(serializers.ModelSerializer):
    rules = FeeRuleSerializer(many=True, read_only=True)

    class Meta:
        model = FeeTemplate
        fields = ["id", "name", "description", "rules"]
        read_only_fields = ["id"]


class AgreementSerializer(serializers.ModelSerializer):
    fee_rules = FeeRuleSerializer(many=True, read_only=True)

    class Meta:
        model = Agreement
        fields = [
            "id",
            "number",
            "agreement_version",
            "status",
            "effective_from",
            "effective_to",
            "fee_template",
            "service_descriptions",
            "fee_descriptions",
            "fee_rules",
        ]
        read_only_fields = ["id", "agreement_version"]


class ContractSerializer(serializers.ModelSerializer):
    agreements = AgreementSerializer(many=True, read_only=True)

    class Meta:
        model = Contract
        fields = ["id", "number", "signed_at", "starts_at", "ends_at", "status", "agreements"]
        read_only_fields = ["id"]


class SettlementProfileSerializer(serializers.ModelSerializer):
    available_deposit = serializers.SerializerMethodField()

    class Meta:
        model = SettlementProfile
        fields = [
            "mode",
            "currency",
            "deposit_balance",
            "deposit_reserved",
            "available_deposit",
            "credit_limit",
            "credit_days",
        ]
        read_only_fields = ["deposit_balance", "deposit_reserved"]

    def get_available_deposit(self, obj) -> str:
        return str(obj.deposit_balance - obj.deposit_reserved)
