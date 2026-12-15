from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework import status as http
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from calendar_app.models import CalendarEvent, Trip, TripConflict
from calendar_app.trip_workspace import trips_visible_to
from common.audit import audit
from common.errors import ApiError
from common.outbox import emit_event
from common.pagination import DefaultPagination
from orders.selectors import orders_visible_to
from services.travel_presentation import service_booking_reference, service_fare, service_itinerary


class TripSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        if instance.order_links.exists() or instance.order_id is None:
            from calendar_app.trip_workspace import trip_data
            request = self.context.get("request")
            if request:
                data = trip_data(instance, request.user)
                data.update({
                    "order": str(instance.order_id) if instance.order_id else None,
                    "order_number": instance.order.number if instance.order_id else "",
                    "order_status": instance.order.status if instance.order_id else "",
                    "request_type": instance.order.request_type if instance.order_id else "",
                    "computed_at": instance.computed_at,
                    "company_name": self.get_company_name(instance) if instance.order_id else "",
                    "operator_name": self.get_operator_name(instance) if instance.order_id else "",
                    "criticality": instance.criticality, "conflicts": self.get_conflicts(instance),
                    "incidents": [], "group_summary": self.get_group_summary(instance) if instance.order_id else None,
                })
                return data
        return super().to_representation(instance)

    order_number = serializers.CharField(source="order.number", read_only=True)
    client_name = serializers.SerializerMethodField()
    company_name = serializers.SerializerMethodField()
    operator_name = serializers.SerializerMethodField()
    order_status = serializers.CharField(source="order.status", read_only=True)
    request_type = serializers.CharField(source="order.request_type", read_only=True)
    participants = serializers.SerializerMethodField()
    services = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()
    conflicts = serializers.SerializerMethodField()
    incidents = serializers.SerializerMethodField()
    group_summary = serializers.SerializerMethodField()

    class Meta:
        model = Trip
        fields = [
            "id",
            "order",
            "order_number",
            "client_name",
            "company_name",
            "operator_name",
            "order_status",
            "request_type",
            "title",
            "starts_at",
            "ends_at",
            "status",
            "criticality",
            "computed_at",
            "participants",
            "services",
            "documents",
            "conflicts",
            "incidents",
            "group_summary",
        ]

    def get_client_name(self, obj):
        order = obj.order
        if order.client_company_id:
            return str(order.client_company)
        return order.client_person.full_name if order.client_person_id else ""

    def get_company_name(self, obj):
        return str(obj.order.client_company) if obj.order.client_company_id else ""

    def get_operator_name(self, obj):
        operator = obj.order.operator
        return (operator.get_full_name() or operator.email) if operator else ""

    def get_participants(self, obj):
        rows = []
        for participant in obj.order.participants.all():
            if participant.status != "active":
                continue
            snapshot = participant.guest_snapshot or {}
            name = (
                participant.person.full_name
                if participant.person_id
                else snapshot.get("full_name")
                or snapshot.get("name")
                or " ".join(
                    value
                    for value in (snapshot.get("surname"), snapshot.get("given_name"))
                    if value
                )
            )
            rows.append({"id": str(participant.id), "name": name, "role": participant.role})
        return rows

    def get_services(self, obj):
        rows = []
        ticketed_statuses = {"issued", "refund_in_progress", "refunded"}
        for service in obj.order.services.all():
            if service.archived_at is not None:
                continue
            obligations = [
                obligation
                for obligation in service.obligations.all()
                if obligation.direction == "client_receivable"
            ]
            rows.append(
                {
                    "id": str(service.id),
                    "kind": service.kind,
                    "title": service.title,
                    "status": service.status,
                    "supplier": str(service.supplier_id) if service.supplier_id else None,
                    "supplier_name": service.supplier.name if service.supplier_id else "",
                    "external_id": service.external_id,
                    "starts_at": service.starts_at,
                    "ends_at": service.ends_at,
                    "itinerary": service_itinerary(service.provider_snapshot),
                    "fare": service_fare(service.provider_snapshot),
                    "currency": service.currency,
                    "client_total": str(service.client_total),
                    "booking_reference": service_booking_reference(service),
                    "payment_deadline": service.payment_deadline,
                    "ticketing_deadline": service.ticketing_deadline,
                    "paid": None
                    if not obligations
                    else not any(
                        obligation.status in {"open", "partial"}
                        and obligation.outstanding_amount > 0
                        for obligation in obligations
                    ),
                    "ticketed": service.status in ticketed_statuses,
                }
            )
        return rows

    def get_documents(self, obj):
        request = self.context.get("request")
        if request:
            from documents.selectors import documents_visible_to
            if not has_permission(request.user, "documents.view"):
                return []
            return [{"id": str(row.pk), "name": row.title, "kind": row.kind, "status": row.status}
                    for row in documents_visible_to(request.user).filter(order=obj.order)]
        return [
            {
                "id": str(document.id),
                "name": document.title,
                "kind": document.kind,
                "status": document.status,
            }
            for document in obj.order.documents.all()
            if document.archived_at is None
        ]

    def get_conflicts(self, obj):
        return TripConflictSerializer(
            [conflict for conflict in obj.conflicts.all() if conflict.resolved_at is None],
            many=True,
        ).data

    def get_incidents(self, obj):
        request = self.context.get("request")
        if request and not has_permission(request.user, "integrations.manage"):
            return []
        return [
            {
                "id": incident.id,
                "error_code": incident.error_code,
                "severity": incident.severity,
                "operation": incident.operation,
                "message": incident.sanitized_error,
                "status": incident.status,
                "service": str(incident.service_id) if incident.service_id else None,
                "service_title": incident.service.title if incident.service_id else "",
                "supplier_name": incident.supplier.name if incident.supplier_id else "",
                "created_at": incident.created_at,
            }
            for incident in obj.order.incidents.all()
            if incident.status != "resolved"
        ]

    def get_group_summary(self, obj):
        try:
            group_order = obj.order.group_order
        except ObjectDoesNotExist:
            return None
        blocks = list(group_order.blocks.all())
        assignments = [
            assignment
            for block in blocks
            for assignment in block.assignments.all()
            if assignment.status not in {"removed", "replaced"}
        ]
        return {
            "bookings": group_order.requested_seats,
            "requested": group_order.requested_seats,
            "confirmed": group_order.confirmed_seats,
            "issued": sum(1 for assignment in assignments if assignment.ticket_number),
            "without_seat": max(group_order.requested_seats - group_order.confirmed_seats, 0),
        }


class TripConflictSerializer(serializers.ModelSerializer):
    class Meta:
        model = TripConflict
        fields = ["id", "kind", "severity", "details", "detected_at", "resolved_at"]


class CalendarEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = CalendarEvent
        fields = [
            "id",
            "kind",
            "title",
            "description",
            "starts_at",
            "ends_at",
            "timezone",
            "order",
            "service",
            "person",
            "supplier",
            "assignee",
            "scope",
            "priority",
            "notification_method",
            "recurrence_rule",
            "criterion",
            "action_on_problem",
            "status",
            "completed_at",
            "version",
        ]
        read_only_fields = ["id", "status", "completed_at", "version"]

    def validate(self, attrs):
        request = self.context.get("request")
        if request is None:
            return attrs
        tenant_id = request.user.tenant_id
        order = attrs.get("order") or getattr(self.instance, "order", None)
        service = attrs.get("service") or getattr(self.instance, "service", None)
        person = attrs.get("person") or getattr(self.instance, "person", None)
        supplier = attrs.get("supplier") or getattr(self.instance, "supplier", None)
        assignee = attrs.get("assignee") or getattr(self.instance, "assignee", None)
        fields = {}
        for field, obj in (
            ("order", order),
            ("service", service),
            ("person", person),
            ("supplier", supplier),
            ("assignee", assignee),
        ):
            if obj and obj.tenant_id != tenant_id:
                fields[field] = ["Объект не найден в текущей организации"]
        if service and order and service.order_id != order.id:
            fields["service"] = ["Услуга должна принадлежать выбранному заказу"]
        if fields:
            raise ApiError(
                code="VALIDATION_ERROR",
                message="Некорректные связи события календаря",
                fields=fields,
                status_code=400,
            )
        return attrs


def _trip_queryset(request):
    return (
        trips_visible_to(request.user).filter(archived_at__isnull=True)
        .select_related(
            "order",
            "order__client_person",
            "order__client_company",
            "order__operator",
        )
        .prefetch_related(
            "order__participants__person",
            "order__services__supplier",
            "order__services__obligations",
            "order__documents",
            "order__incidents__service",
            "order__incidents__supplier",
            "order__group_order__blocks__assignments",
            "conflicts",
        )
    )


class TripListView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination

    def get(self, request):
        qs = _trip_queryset(request)
        params = request.query_params
        if from_date := params.get("from"):
            qs = qs.filter(starts_at__gte=from_date)
        if to_date := params.get("to"):
            qs = qs.filter(starts_at__lte=to_date)
        if trip_status := params.get("status"):
            qs = qs.filter(status=trip_status)
        page = self.paginate_queryset(qs.order_by("starts_at"))
        return self.get_paginated_response(TripSerializer(page, many=True, context={"request": request}).data)


class TripConflictsView(APIView):
    permission_classes = [require("orders.view")]

    def get(self, request, trip_id):
        trip = trips_visible_to(request.user).filter(pk=trip_id, archived_at__isnull=True).first()
        if trip is None:
            raise ApiError(code="NOT_FOUND", message="Поездка не найдена", status_code=404)
        conflicts = trip.conflicts.filter(resolved_at__isnull=True)
        return Response(TripConflictSerializer(conflicts, many=True).data)


def _events_qs(request):
    return CalendarEvent.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True).filter(
        Q(scope__in=["team", "tenant"]) | Q(assignee=request.user) | Q(created_by=request.user)
    ).filter(Q(order__isnull=True) | Q(order__in=orders_visible_to(request.user)))


class CalendarEventListCreateView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination
    serializer_class = CalendarEventSerializer

    def get(self, request):
        qs = _events_qs(request)
        params = request.query_params
        if from_date := params.get("from"):
            qs = qs.filter(starts_at__gte=from_date)
        if to_date := params.get("to"):
            qs = qs.filter(starts_at__lte=to_date)
        if kind := params.get("kind"):
            qs = qs.filter(kind=kind)
        if event_status := params.get("status"):
            qs = qs.filter(status=event_status)
        page = self.paginate_queryset(qs.order_by("starts_at"))
        return self.get_paginated_response(CalendarEventSerializer(page, many=True).data)

    def post(self, request):
        serializer = CalendarEventSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        event = serializer.save(
            tenant_id=request.user.tenant_id,
            created_by=request.user,
            assignee=serializer.validated_data.get("assignee") or request.user,
        )
        emit_event(
            "calendar.event.updated", event, payload={"action": "created"}, audience_user=event.assignee
        )
        audit("calendar.event_created", actor=request.user, resource=event, request=request)
        return Response(CalendarEventSerializer(event).data, status=http.HTTP_201_CREATED)


class CalendarEventCheckDuplicateView(APIView):
    permission_classes = [require("orders.view")]

    def post(self, request):
        starts_at = request.data.get("starts_at")
        title = str(request.data.get("title", "")).strip()
        if not starts_at or not title:
            raise ApiError(code="VALIDATION_ERROR", message="Нужны title и starts_at", status_code=400)
        candidates = _events_qs(request).filter(title__iexact=title, starts_at=starts_at, status="scheduled")
        return Response({"duplicates": CalendarEventSerializer(candidates, many=True).data})


class CalendarEventCompleteView(APIView):
    permission_classes = [require("orders.view")]

    def post(self, request, event_id):
        event = _events_qs(request).filter(pk=event_id).first()
        if event is None:
            raise ApiError(code="NOT_FOUND", message="Событие не найдено", status_code=404)
        if event.status != CalendarEvent.Status.SCHEDULED:
            raise ApiError(
                code="INVALID_EVENT_STATUS", message="Событие уже завершено/отменено", status_code=409
            )
        occurrence_at = request.data.get("occurrence_at")
        if event.recurrence_rule and occurrence_at:
            from calendar_app.models import CalendarEventOccurrence

            occurrence, _ = CalendarEventOccurrence.objects.get_or_create(
                event=event, occurs_at=occurrence_at
            )
            occurrence.status = "done"
            occurrence.completed_at = timezone.now()
            occurrence.completed_by = request.user
            occurrence.save()
        else:
            event.status = CalendarEvent.Status.DONE
            event.completed_at = timezone.now()
            event.completed_by = request.user
            event.save(update_fields=["status", "completed_at", "completed_by"])
        emit_event("calendar.event.updated", event, payload={"action": "completed"})
        audit("calendar.event_completed", actor=request.user, resource=event, request=request)
        return Response(CalendarEventSerializer(event).data)


class CalendarEventRescheduleView(APIView):
    permission_classes = [require("orders.view")]

    def post(self, request, event_id):
        event = _events_qs(request).filter(pk=event_id).first()
        if event is None:
            raise ApiError(code="NOT_FOUND", message="Событие не найдено", status_code=404)
        new_starts = request.data.get("starts_at")
        if not new_starts:
            raise ApiError(
                code="VALIDATION_ERROR",
                message="starts_at обязателен",
                fields={"starts_at": ["Обязательное поле"]},
                status_code=400,
            )
        old = event.starts_at
        serializer = CalendarEventSerializer(
            event,
            data={"starts_at": new_starts, "ends_at": request.data.get("ends_at")},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(version=event.version + 1, updated_by=request.user)
        emit_event("calendar.event.updated", event, payload={"action": "rescheduled"})
        audit(
            "calendar.event_rescheduled",
            actor=request.user,
            resource=event,
            request=request,
            before={"starts_at": str(old)},
            after={"starts_at": new_starts},
        )
        return Response(CalendarEventSerializer(event).data)


class CalendarFeedView(APIView):
    """GET /calendar/feed/?from=&to=&view= — сводный feed поездок и событий."""

    permission_classes = [require("orders.view")]

    def get(self, request):
        from_date = serializers.DateTimeField().run_validation(request.query_params["from"]) if request.query_params.get("from") else None
        to_date = serializers.DateTimeField().run_validation(request.query_params["to"]) if request.query_params.get("to") else None
        if from_date and to_date and from_date > to_date:
            raise serializers.ValidationError({"to": "Конец периода должен быть после начала"})
        events = _events_qs(request).filter(status="scheduled")
        trips = _trip_queryset(request)
        if from_date:
            events = events.filter(Q(ends_at__gte=from_date) | Q(ends_at__isnull=True, starts_at__gte=from_date))
            trips = trips.filter(Q(ends_at__gte=from_date) | Q(ends_at__isnull=True, starts_at__gte=from_date))
        if to_date:
            events = events.filter(starts_at__lte=to_date)
            trips = trips.filter(starts_at__lte=to_date)
        extra_events = _deadline_events(request, from_date, to_date)
        return Response(
            {
                "events": [*CalendarEventSerializer(events.order_by("starts_at")[:500], many=True).data, *extra_events],
                "trips": TripSerializer(trips.order_by("starts_at")[:500], many=True, context={"request": request}).data,
            }
        )


def _deadline_events(request, from_date, to_date):
    """Project current deadlines rather than copying mutable dates into calendar rows."""
    from offers.models import Proposal
    from orders.models import OrderTask
    from services.models import OrderService

    visible = orders_visible_to(request.user).filter(archived_at__isnull=True)
    rows = []

    def between(qs, field):
        qs = qs.filter(**{f"{field}__isnull": False})
        if from_date:
            qs = qs.filter(**{f"{field}__gte": from_date})
        if to_date:
            qs = qs.filter(**{f"{field}__lte": to_date})
        return qs.order_by(field, "id")[:500]

    def event(obj, field, title, source, kind="control", assignee=None):
        return {
            "id": f"{source}:{obj.pk}:{field}", "kind": kind, "title": title,
            "description": getattr(obj, "description", ""), "starts_at": getattr(obj, field), "ends_at": None,
            "order": str(obj.order_id) if obj.order_id else None,
            "assignee": str(assignee) if assignee else None,
            "priority": getattr(obj, "priority", "normal"), "status": "scheduled",
            "source": source, "source_id": str(obj.pk), "source_order": str(obj.order_id) if obj.order_id else None,
            "read_only": source != "order_task",
        }

    tasks = OrderTask.objects.filter(tenant_id=request.user.tenant_id, order__archived_at__isnull=True, archived_at__isnull=True, status__in=["open", "in_progress"]).filter(Q(order__in=visible) | Q(assignee=request.user) | Q(coexecutors=request.user))
    for task in between(tasks.distinct(), "due_at"):
        rows.append(event(task, "due_at", task.title, "order_task", "task", task.assignee_id))
    services = OrderService.objects.filter(tenant_id=request.user.tenant_id, order__in=visible, archived_at__isnull=True).exclude(status__in=["cancelled", "refunded", "failed"])
    for field, label in (("payment_deadline", "Срок оплаты"), ("ticketing_deadline", "Срок выписки")):
        pending = services.exclude(status="issued") if field == "ticketing_deadline" else services
        for service in between(pending, field):
            rows.append(event(service, field, f"{label}: {service.title}", "service_deadline", assignee=service.responsible_id))
    proposals = Proposal.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True, status__in=["prepared", "sent", "under_review"]).filter(Q(order__in=visible) | Q(order__isnull=True)) if has_permission(request.user, "offers.view") else Proposal.objects.none()
    for proposal in between(proposals, "valid_until"):
        rows.append(event(proposal, "valid_until", f"Срок действия КП {proposal.number}", "proposal_deadline"))
    return sorted(rows, key=lambda row: (row["starts_at"], row["id"]))
