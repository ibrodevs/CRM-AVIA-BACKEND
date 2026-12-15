from rest_framework import serializers

from accounts.models import User
from common.money import money_dict
from crm.models import Agreement, Company, Person
from orders.models import Order, OrderParticipant, OrderTask, Route, RoutePoint
from services.models import SERVICE_KIND_CHOICES

PERSON_DOCUMENT_KIND_LABEL = {
    "foreign_passport": "Загранпаспорт",
    "national_passport": "Общегражданский паспорт",
    "id_card": "ID-карта",
    "birth_certificate": "Свидетельство о рождении",
    "visa": "Виза",
    "other": "Документ",
}


def _document_payload(document, request=None) -> dict:
    from accounts.permissions import has_permission
    from common.fields import mask_tail

    number = document.number if request and has_permission(request.user, "crm.view_person_documents") else mask_tail(document.number)
    return {
        "id": str(document.id),
        "type": document.type,
        "docType": PERSON_DOCUMENT_KIND_LABEL.get(document.type, document.type),
        "number": number,
        "docNo": number,
        "expires_at": document.expires_at,
        "docExpiry": document.expires_at.strftime("%d.%m.%Y") if document.expires_at else "",
        "issuing_country": document.issuing_country,
        "citizenship": document.nationality or document.issuing_country,
        "status": document.status,
    }


class RoutePointSerializer(serializers.ModelSerializer):
    class Meta:
        model = RoutePoint
        fields = [
            "id",
            "sequence",
            "location_code",
            "location_type",
            "location_name",
            "local_datetime",
            "timezone",
        ]
        read_only_fields = ["id", "sequence"]


class RouteSerializer(serializers.ModelSerializer):
    points = RoutePointSerializer(many=True, read_only=True)

    class Meta:
        model = Route
        fields = ["id", "kind", "points", "version"]


class ParticipantSerializer(serializers.ModelSerializer):
    person_name = serializers.CharField(source="person.full_name", read_only=True, default="")
    person_birth_date = serializers.DateField(source="person.birth_date", read_only=True)
    person_citizenship = serializers.CharField(source="person.citizenship", read_only=True, default="")
    person_phone = serializers.CharField(source="person.phone", read_only=True, default="")
    person_email = serializers.CharField(source="person.email", read_only=True, default="")
    booking_document_detail = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()

    class Meta:
        model = OrderParticipant
        fields = [
            "id",
            "person",
            "person_name",
            "person_birth_date",
            "person_citizenship",
            "person_phone",
            "person_email",
            "guest_snapshot",
            "role",
            "group_name",
            "subgroup_name",
            "is_contact",
            "booking_document",
            "booking_document_detail",
            "documents",
            "status",
            "notes",
        ]
        read_only_fields = ["id", "status"]

    def get_booking_document_detail(self, obj):
        if not obj.booking_document_id:
            return None
        return _document_payload(obj.booking_document, self.context.get("request"))

    def get_documents(self, obj):
        request = self.context.get("request")
        if obj.person_id:
            documents = [doc for doc in obj.person.documents.all() if doc.status == "active"]
            if obj.booking_document_id and all(doc.id != obj.booking_document_id for doc in documents):
                documents.insert(0, obj.booking_document)
            return [_document_payload(document, request) for document in documents]
        snapshot = obj.guest_snapshot or {}
        return snapshot.get("documents") or []

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        order = attrs.get("order") or getattr(instance, "order", None)
        person = attrs.get("person", getattr(instance, "person", None))
        guest_snapshot = attrs.get("guest_snapshot", getattr(instance, "guest_snapshot", None))
        booking_document = attrs.get("booking_document", getattr(instance, "booking_document", None))

        if person is None and not guest_snapshot:
            raise serializers.ValidationError(
                {"guest_snapshot": ["Укажите существующего человека или данные гостевого пассажира"]}
            )
        if person is not None and guest_snapshot:
            raise serializers.ValidationError(
                {"guest_snapshot": ["Для существующего человека guest_snapshot должен быть пустым"]}
            )

        tenant_id = getattr(order, "tenant_id", None)
        if tenant_id is not None and person is not None and person.tenant_id != tenant_id:
            raise serializers.ValidationError({"person": ["Человек относится к другому tenant"]})
        if tenant_id is not None and booking_document is not None and booking_document.tenant_id != tenant_id:
            raise serializers.ValidationError({"booking_document": ["Документ относится к другому tenant"]})
        if booking_document is not None and person is not None and booking_document.person_id != person.id:
            raise serializers.ValidationError(
                {"booking_document": ["Документ не принадлежит выбранному человеку"]}
            )

        if guest_snapshot:
            snapshot = dict(guest_snapshot)
            name = str(snapshot.get("name", "")).strip()
            if not name:
                raise serializers.ValidationError({"guest_snapshot": ["Укажите ФИО гостевого пассажира"]})
            documents = snapshot.get("documents", [])
            if documents is not None and not isinstance(documents, list):
                raise serializers.ValidationError(
                    {"guest_snapshot": ["Поле documents должно быть списком"]}
                )
            snapshot["name"] = name
            snapshot["documents"] = documents or []
            attrs["guest_snapshot"] = snapshot

        return attrs


class OrderTaskSerializer(serializers.ModelSerializer):
    status = serializers.ChoiceField(choices=["open", "in_progress", "completed", "cancelled"], required=False)
    priority = serializers.ChoiceField(choices=["low", "normal", "high", "critical"], required=False)
    order = serializers.UUIDField(source="order_id", read_only=True)
    order_number = serializers.CharField(source="order.number", read_only=True)
    coexecutor_names = serializers.SerializerMethodField()
    assignee_name = serializers.SerializerMethodField()
    assignee_email = serializers.EmailField(source="assignee.email", read_only=True)

    class Meta:
        model = OrderTask
        fields = [
            "id",
            "order",
            "order_number",
            "title",
            "description",
            "assignee",
            "assignee_name",
            "assignee_email",
            "coexecutors",
            "coexecutor_names",
            "version",
            "due_at",
            "priority",
            "status",
            "completed_at",
            "created_at",
        ]
        read_only_fields = ["id", "completed_at", "created_at", "version"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        queryset = User.objects.all()
        if request and getattr(request.user, "tenant_id", None):
            queryset = queryset.filter(tenant_id=request.user.tenant_id)
        self.fields["assignee"].queryset = queryset
        self.fields["coexecutors"].child_relation.queryset = queryset.filter(status="active", archived_at__isnull=True)

    def get_coexecutor_names(self, obj):
        return [{"id": str(user.pk), "name": user.get_full_name() or user.email} for user in obj.coexecutors.all()]

    def validate_coexecutors(self, values):
        if len({value.pk for value in values}) != len(values):
            raise serializers.ValidationError("Соисполнители повторяются")
        return values

    def get_assignee_name(self, obj) -> str:
        if not obj.assignee_id:
            return ""
        return obj.assignee.get_full_name() or obj.assignee.email

    def validate_assignee(self, value):
        request = self.context.get("request")
        if value is not None and (value.status != "active" or value.archived_at is not None):
            raise serializers.ValidationError("Сотрудник неактивен")
        if value is not None and request and value.tenant_id != request.user.tenant_id:
            raise serializers.ValidationError("Сотрудник относится к другому tenant")
        return value


class OrderListSerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    operator_name = serializers.CharField(source="operator.get_full_name", read_only=True, default="")
    status_display = serializers.SerializerMethodField()
    status_color = serializers.SerializerMethodField()

    def _status_info(self, obj):
        from orders.workflow import workflow_for
        if not hasattr(self, "_workflow_catalogs"):
            self._workflow_catalogs = {}
        if obj.tenant_id not in self._workflow_catalogs:
            self._workflow_catalogs[obj.tenant_id] = {s["code"]: s for s in workflow_for(obj.tenant_id)["statuses"]}
        return self._workflow_catalogs[obj.tenant_id].get(obj.status, {"name": obj.get_status_display(), "color": "#64748b"})

    def get_status_display(self, obj) -> str:
        return self._status_info(obj)["name"]

    def get_status_color(self, obj) -> str:
        return self._status_info(obj)["color"]
    services_count = serializers.SerializerMethodField()
    total_amount = serializers.SerializerMethodField()
    totals_by_currency = serializers.SerializerMethodField()
    service_kind = serializers.SerializerMethodField()

    passenger_picker = serializers.SerializerMethodField()

    def get_passenger_picker(self, obj) -> dict | None:
        if not self.context.get('passenger_picker'):
            return None
        members = [m for m in obj.participants.all() if not m.archived_at and m.status != 'removed' and m.person_id]
        services = [s for s in obj.services.all() if not s.archived_at]
        references = []
        def collect(value, depth=0):
            if depth > 8 or len(references) >= 30:
                return
            if isinstance(value, dict):
                for key, entry in value.items():
                    if str(key).lower() in {'pnr', 'record_locator', 'ticket_number', 'ticketnumber', 'ticket_no'} and isinstance(entry, (str, int)):
                        references.append(str(entry))
                    elif isinstance(entry, (dict, list)):
                        collect(entry, depth + 1)
            elif isinstance(value, list):
                for entry in value[:100]:
                    collect(entry, depth + 1)
        for service in services:
            collect(service.provider_snapshot)
        return {'people_count':len({m.person_id for m in members}), 'people':[m.person.full_name for m in members],
                'route':' · '.join(s.title for s in services[:4]), 'references': references,
                'starts_at':obj.planned_start.isoformat() if obj.planned_start else next((s.starts_at.isoformat() for s in services if s.starts_at),''),
                'ends_at':obj.planned_end.isoformat() if obj.planned_end else next((s.ends_at.isoformat() for s in reversed(services) if s.ends_at),'')}

    class Meta:
        model = Order
        fields = [
            "id",
            "number",
            "passenger_picker",
            "request_type",
            "status",
            "status_display",
            "status_color",
            "stage",
            "priority",
            "client_person",
            "client_company",
            "client_name",
            "operator",
            "operator_name",
            "planned_start",
            "planned_end",
            "base_currency",
            "services_count",
            "total_amount",
            "totals_by_currency",
            "service_kind",
            "is_group",
            "created_at",
            "version",
        ]

    def get_client_name(self, obj) -> str:
        if obj.client_person_id:
            return obj.client_person.full_name
        if obj.client_company_id:
            return str(obj.client_company)
        return ""

    def _services(self, obj):
        return list(obj.services.all())

    def get_services_count(self, obj) -> int:
        return len(self._services(obj))

    def get_totals_by_currency(self, obj) -> list[dict]:
        from decimal import Decimal

        totals = {}
        for service in self._services(obj):
            if service.status in {"cancelled", "failed"}:
                continue
            totals[service.currency] = totals.get(service.currency, Decimal(0)) + (service.client_total or 0)
        return [money_dict(amount, currency) for currency, amount in sorted(totals.items())]

    def get_total_amount(self, obj) -> str:
        # The scalar is denominated in base_currency; other currencies stay separate.
        return next((row["amount"] for row in self.get_totals_by_currency(obj)
                     if row["currency"] == obj.base_currency), "0.00")

    def get_service_kind(self, obj) -> str:
        services = self._services(obj)
        return services[0].kind if services else ""


class OrderDetailSerializer(OrderListSerializer):
    booking_contact = serializers.SerializerMethodField()

    def get_booking_contact(self, obj):
        from booking.contacts import requires_booking_contact
        from orders.contacts import resolve_order_contact

        return {**resolve_order_contact(obj), "required": requires_booking_contact(obj.services.all())}

    def validate_contact_person(self, person):
        request = self.context.get("request")
        tenant_id = request.user.tenant_id if request else self.instance.tenant_id
        if person is not None and (person.tenant_id != tenant_id or person.archived_at):
            raise serializers.ValidationError("Контактное лицо недоступно")
        return person

    route = RouteSerializer(read_only=True)
    participants = serializers.SerializerMethodField()

    class Meta(OrderListSerializer.Meta):
        fields = OrderListSerializer.Meta.fields + [
            "contact_person",
            "booking_contact",
            "source",
            "preferred_channel",
            "agreement",
            "agreement_snapshot",
            "purpose",
            "comment",
            "cancelled_at",
            "cancelled_reason",
            "route",
            "participants",
            "updated_at",
        ]

    def get_participants(self, obj):
        return ParticipantSerializer(
            obj.participants.filter(status="active")
            .select_related("person", "booking_document")
            .prefetch_related("person__documents"),
            many=True,
            context=self.context,
        ).data


class ReceiptOrderServiceCreateSerializer(serializers.Serializer):
    """Услуга, уже подтверждённая загруженной квитанцией."""

    import_id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=SERVICE_KIND_CHOICES)
    title = serializers.CharField(max_length=255)
    passenger_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    starts_at = serializers.DateTimeField(required=False, allow_null=True)
    currency = serializers.CharField(max_length=3)
    supplier_cost = serializers.DecimalField(max_digits=14, decimal_places=2)
    agency_fee = serializers.DecimalField(max_digits=14, decimal_places=2, default=0)
    markup = serializers.DecimalField(max_digits=14, decimal_places=2, default=0)
    commission = serializers.DecimalField(max_digits=14, decimal_places=2, default=0)
    client_total = serializers.DecimalField(max_digits=14, decimal_places=2)


class OrderCreateSerializer(serializers.Serializer):
    request_type = serializers.ChoiceField(
        choices=Order.RequestType.choices, default=Order.RequestType.INDIVIDUAL
    )
    client_person = serializers.PrimaryKeyRelatedField(
        queryset=Person.objects.all(), required=False, allow_null=True
    )
    client_company = serializers.PrimaryKeyRelatedField(
        queryset=Company.objects.all(), required=False, allow_null=True
    )
    contact_person = serializers.PrimaryKeyRelatedField(
        queryset=Person.objects.all(), required=False, allow_null=True
    )
    priority = serializers.ChoiceField(choices=Order.Priority.choices, default=Order.Priority.NORMAL)
    source = serializers.CharField(required=False, allow_blank=True, max_length=32)
    preferred_channel = serializers.CharField(required=False, allow_blank=True, max_length=32)
    base_currency = serializers.CharField(default="RUB", max_length=3)
    agreement = serializers.PrimaryKeyRelatedField(
        queryset=Agreement.objects.all(), required=False, allow_null=True
    )
    planned_start = serializers.DateField(required=False, allow_null=True)
    planned_end = serializers.DateField(required=False, allow_null=True)
    purpose = serializers.CharField(required=False, allow_blank=True, max_length=255)
    comment = serializers.CharField(required=False, allow_blank=True)
    route = serializers.DictField(required=False, allow_null=True)
    participants = serializers.ListField(child=serializers.DictField(), required=False)
    receipt_services = ReceiptOrderServiceCreateSerializer(many=True, required=False)

    def validate_contact_person(self, person):
        request = self.context.get("request")
        if (
            person is not None
            and request
            and (person.tenant_id != request.user.tenant_id or person.archived_at)
        ):
            raise serializers.ValidationError("Контактное лицо недоступно")
        return person

    def validate(self, attrs):
        person, company = attrs.get("client_person"), attrs.get("client_company")
        if bool(person) == bool(company):
            raise serializers.ValidationError(
                {"client_person": ["Укажите клиента: физлицо или компанию (ровно одно)"]}
            )
        route = attrs.get("route")
        if route:
            from django.conf import settings

            points = route.get("points", [])
            if len(points) < 2:
                raise serializers.ValidationError({"route": ["Маршрут содержит минимум 2 точки"]})
            if route.get("kind") == "multi_city" and len(points) > settings.MULTI_CITY_MAX_SEGMENTS + 1:
                raise serializers.ValidationError(
                    {"route": [f"Максимум {settings.MULTI_CITY_MAX_SEGMENTS} сегментов multi-city"]}
                )

        return attrs


def order_finance_summary(order: Order) -> dict:
    """Финансовая сводка заказа из услуг/ledger (агрегаты не приходят от клиента)."""
    from decimal import Decimal

    totals: dict[str, Decimal] = {}
    for service in order.services.exclude(status__in=["cancelled", "failed"]):
        if service.client_total is not None:
            totals[service.currency] = totals.get(service.currency, Decimal(0)) + service.client_total
    paid: dict[str, Decimal] = {}
    outstanding: dict[str, Decimal] = {}
    from finance.models import FinancialObligation

    for obligation in FinancialObligation.objects.filter(
        order=order, direction="client_receivable"
    ).exclude(status="cancelled"):
        paid[obligation.currency] = paid.get(obligation.currency, Decimal(0)) + obligation.paid_amount
        outstanding[obligation.currency] = (
            outstanding.get(obligation.currency, Decimal(0)) + obligation.outstanding_amount
        )
    return {
        "services_total": [money_dict(v, k) for k, v in totals.items()],
        "paid": [money_dict(v, k) for k, v in paid.items()],
        "outstanding": [money_dict(v, k) for k, v in outstanding.items()],
        "services_count": order.services.count(),
    }
