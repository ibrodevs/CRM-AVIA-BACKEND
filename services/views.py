from datetime import datetime, time

from django.db import transaction
from django.db.models import Case, IntegerField, Prefetch, When
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import serializers
from rest_framework import status as http
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, has_service_action, require
from common.audit import audit
from common.errors import ApiError, TransitionForbiddenError
from common.idempotency import idempotent_command
from common.jobs import enqueue
from common.locking import check_version
from common.money import MoneyField
from common.outbox import emit_event
from common.pagination import DefaultPagination
from integrations.adapters import AdapterContext, AdapterError, adapter_for_service, get_adapter
from orders.selectors import get_order_or_404, orders_visible_to
from services.models import (
    SERVICE_TRANSITIONS,
    OrderService,
    SearchSession,
    ServiceExtra,
    ServiceExtraCatalogItem,
    ServiceOffer,
    ServicePassenger,
)


class HotelLocationSuggestionsView(APIView):
    permission_classes = [require("services.search")]

    def get(self, request):
        # Supplier-specific sandbox options, never a shared CRM hotel dictionary.
        from integrations.hotelbook import TEST_HOTELS
        from services.job_handlers import _suppliers_for_search

        query = str(request.query_params.get("q", "")).strip()[:120]

        def normalize(text):
            return " ".join(str(text).casefold().replace("ё", "е").replace("-", " ").split())

        results = []
        provider_errors = []
        scoped = False
        for supplier in _suppliers_for_search(SearchSession(tenant=request.user.tenant, kind="hotel")):
            if supplier is None or supplier.tenant_id != request.user.tenant_id:
                continue
            for candidate in supplier.credentials.filter(tenant_id=request.user.tenant_id, status="active", archived_at__isnull=True):
                try:
                    adapter = get_adapter(candidate.provider_adapter)
                    if not hasattr(adapter, "locations") or candidate.environment != adapter.configured_environment():
                        continue
                    scoped = True
                    if len(query) < 2:
                        continue
                    ctx = AdapterContext(tenant_id=request.user.tenant_id, supplier_id=supplier.id)
                    locations = adapter.locations(ctx, query, partial=True) if adapter.key == "aanda" else adapter.locations(ctx, query)
                    for city in locations[:10]:
                        results.append({"id": f"{adapter.key}:{supplier.id}:{city['city_code']}", "value": city["name"], "title": city["name"], "label": city["name"], "kind": "Город", "subtitle": f"{supplier.name} · {city['country']}", "source": adapter.key, "city_code": city["city_code"], "country_code": city["country_code"], "supplier_id": str(supplier.id)})
                except AdapterError as exc:
                    provider_errors.append({"supplier_id": str(supplier.id), "provider_adapter": candidate.provider_adapter, "error_code": exc.code})
            credential = (
                supplier.credentials.filter(
                    tenant_id=request.user.tenant_id, provider_adapter="hotelbook", status="active", archived_at__isnull=True
                )
                .order_by("id")
                .first()
            )
            if (
                credential is None
                or credential.provider_adapter != "hotelbook"
                or credential.environment not in ("sandbox", "test")
            ):
                continue
            scoped = True
            if len(query) < 2:
                continue
            for hotel_id, name in TEST_HOTELS.items():
                if normalize(query) in normalize(name) or str(hotel_id).startswith(query):
                    results.append(
                        {
                            "id": f"hotelbook:{supplier.id}:{hotel_id}",
                            "value": name,
                            "title": name,
                            "label": name,
                            "kind": "Отель",
                            "subtitle": f"Hotelbook · тестовый отель {hotel_id}",
                            "source": "hotelbook",
                            "hotel_id": hotel_id,
                            "supplier_id": str(supplier.id),
                        }
                    )
        return Response({"results": results[:10], "provider_specific": scoped, "provider_errors": provider_errors})


class SearchSessionSerializer(serializers.ModelSerializer):
    provider_runs = serializers.SerializerMethodField()
    offers_count = serializers.SerializerMethodField()

    class Meta:
        model = SearchSession
        fields = ["id", "kind", "criteria", "status", "order", "expires_at", "created_at", "provider_runs", "offers_count"]

    def get_offers_count(self, obj):
        return obj.offers.count()

    def get_provider_runs(self, obj):
        return [
            {
                "id": str(r.id),
                "supplier": str(r.supplier_id) if r.supplier_id else None,
                "provider_adapter": r.provider_adapter,
                "status": r.status,
                "offers_count": r.offers_count,
                "error_code": r.error_code,
            }
            for r in obj.provider_runs.all()
        ]


class ServiceOfferSerializer(serializers.ModelSerializer):
    itinerary = serializers.SerializerMethodField()

    def get_itinerary(self, obj):
        from services.hotel_presentation import hotel_map_coordinates

        itinerary = obj.itinerary or {}
        return {**itinerary, **hotel_map_coordinates(itinerary, obj.raw_snapshot, obj.provider_adapter)}

    price = MoneyField(amount_field="price_amount", currency_field="price_currency")

    class Meta:
        model = ServiceOffer
        fields = [
            "id",
            "kind",
            "supplier",
            "provider_adapter",
            "external_key",
            "is_manual",
            "itinerary",
            "fare",
            "price",
            "availability",
            "expires_at",
            "applied_markup_rules",
            "compliance",
            "created_at",
        ]


class OrderServiceSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request and not has_permission(request.user, "finance.view"):
            for field in ("supplier_cost", "taxes", "agency_fee", "markup", "commission", "discount"):
                data.pop(field, None)
        return data

    def validate(self, attrs):
        request = self.context.get("request")
        for field in ("supplier", "responsible"):
            obj = attrs.get(field)
            if obj and request and (obj.tenant_id != request.user.tenant_id or obj.archived_at is not None):
                raise serializers.ValidationError({field: "Объект недоступен в текущем пространстве"})
        starts = attrs.get("starts_at", getattr(self.instance, "starts_at", None))
        ends = attrs.get("ends_at", getattr(self.instance, "ends_at", None))
        if starts and ends and ends < starts:
            raise serializers.ValidationError({"ends_at": "Окончание раньше начала"})
        for field in ("supplier_cost", "client_total", "taxes", "agency_fee", "markup", "commission", "discount"):
            if attrs.get(field) is not None and attrs[field] < 0:
                raise serializers.ValidationError({field: "Сумма не может быть отрицательной"})
        return attrs

    fare = serializers.SerializerMethodField()

    def get_fare(self, obj):
        from services.travel_presentation import service_fare
        return service_fare(obj.provider_snapshot, obj.cancellation_rules)

    booking_reference = serializers.SerializerMethodField()

    def get_booking_reference(self, obj):
        from services.travel_presentation import service_booking_reference
        return service_booking_reference(obj)

    itinerary = serializers.SerializerMethodField()

    def get_itinerary(self, obj):
        from services.travel_presentation import service_itinerary
        return service_itinerary(obj.provider_snapshot)

    hotel_documents = serializers.SerializerMethodField()
    hotel_details = serializers.SerializerMethodField()

    def get_hotel_details(self, obj):
        from services.hotel_presentation import hotel_service_details
        return hotel_service_details(obj.provider_snapshot)

    def get_hotel_documents(self, obj):
        from documents.hotel_certificate import hotel_capabilities

        return hotel_capabilities(obj.provider_snapshot or {})

    client_price = MoneyField(amount_field="client_total", currency_field="currency")
    order_number = serializers.CharField(source="order.number", read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, default="")
    passengers_count = serializers.SerializerMethodField()
    passengers = serializers.SerializerMethodField()
    responsible_name = serializers.SerializerMethodField()

    class Meta:
        model = OrderService
        fields = [
            "id",
            "order",
            "order_number",
            "kind",
            "status",
            "title",
            "supplier",
            "supplier_name",
            "passengers_count",
            "passengers",
            "external_id",
            "source",
            "starts_at",
            "ends_at",
            "currency",
            "supplier_cost",
            "taxes",
            "agency_fee",
            "markup",
            "commission",
            "discount",
            "client_total",
            "client_price",
            "hotel_documents",
            "hotel_details",
            "itinerary",
            "booking_reference",
            "fare",
            "payment_deadline",
            "ticketing_deadline",
            "responsible",
            "responsible_name",
            "policy_compliance",
            "cancellation_rules",
            "version",
            "created_at",
        ]
        read_only_fields = ["id", "order", "status", "version", "created_at"]

    def get_responsible_name(self, obj):
        return obj.responsible.get_full_name() if obj.responsible_id else ""

    def get_passengers_count(self, obj) -> int:
        if hasattr(obj, "_list_passengers"):
            return len(obj._list_passengers)
        return obj.passengers.exclude(status__in=["cancelled", "replaced"]).count()

    def get_passengers(self, obj):
        rows = obj._list_passengers if hasattr(obj, "_list_passengers") else obj.passengers.select_related("participant", "participant__person").exclude(
            status__in=["cancelled", "replaced"]
        )
        return [
            {
                "id": str(row.id),
                "participant": str(row.participant_id),
                "name": row.participant.person.full_name
                if row.participant.person_id
                else (row.participant.guest_snapshot or {}).get("name", ""),
                "fare_code": row.fare_code,
                "seat_ref": row.seat_ref,
                "room_ref": row.room_ref,
                "currency": row.currency,
                "price": str(row.price) if row.price is not None else None,
                "status": row.status,
            }
            for row in rows
        ]


class ServiceListView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination

    def get(self, request):
        qs = OrderService.objects.filter(
            tenant_id=request.user.tenant_id, archived_at__isnull=True,
            order__in=orders_visible_to(request.user).filter(archived_at__isnull=True),
        ).select_related("order", "supplier", "responsible").prefetch_related(Prefetch(
            "passengers", queryset=ServicePassenger.objects.exclude(status__in=["cancelled", "replaced"])
            .select_related("participant__person"), to_attr="_list_passengers",
        ))
        if kind := request.query_params.get("kind"):
            qs = qs.filter(kind=kind)
        if service_status := request.query_params.get("status"):
            qs = qs.filter(status=service_status)
        if order_id := request.query_params.get("order"):
            qs = qs.filter(order_id=order_id)
        page = self.paginate_queryset(qs.order_by("-created_at"))
        return self.get_paginated_response(OrderServiceSerializer(page, many=True, context={"request": request}).data)


class ServiceExtraSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceExtra
        fields = [
            "id",
            "catalog_item",
            "name",
            "stage",
            "availability",
            "passenger",
            "quantity",
            "price",
            "currency",
            "fee",
            "status",
            "emd_reference",
        ]
        read_only_fields = ["id", "status"]


class ServiceExtraCatalogSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceExtraCatalogItem
        fields = ["id", "kind", "code", "name", "stage", "default_fee", "currency", "is_active"]
        read_only_fields = ["id"]

    def validate(self, attrs):
        request = self.context.get("request")
        if request is None:
            return attrs
        code = attrs.get("code") or getattr(self.instance, "code", "")
        qs = ServiceExtraCatalogItem.objects.filter(tenant_id=request.user.tenant_id, code=code)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ApiError(
                code="VALIDATION_ERROR",
                message="Дополнительная услуга с таким кодом уже существует",
                fields={"code": ["Код должен быть уникальным"]},
                status_code=400,
            )
        return attrs


class SearchCreateView(APIView):
    permission_classes = [require("services.search")]

    def post(self, request):
        kind = str(request.data.get("kind", ""))
        criteria = request.data.get("criteria")
        if kind not in [k for k, _ in SearchSession._meta.get_field("kind").choices]:
            raise ApiError(
                code="VALIDATION_ERROR",
                message="Неизвестный kind",
                fields={"kind": ["Недопустимое значение"]},
                status_code=400,
            )
        if not isinstance(criteria, dict):
            raise ApiError(
                code="VALIDATION_ERROR",
                message="criteria обязателен",
                fields={"criteria": ["Обязательный объект"]},
                status_code=400,
            )
        if kind == "avia" and "passenger_types" in criteria:
            counts = criteria["passenger_types"]
            keys = ("adults", "children", "infants_without_seat", "infants_with_seat")
            if not isinstance(counts, dict) or any(type(counts.get(key, 0)) is not int or counts.get(key, 0) < 0 for key in keys):
                raise ApiError(code="VALIDATION_ERROR", message="Проверьте состав пассажиров", status_code=400)
            if counts.get("adults", 0) < 1 or counts.get("infants_without_seat", 0) > counts.get("adults", 0):
                raise ApiError(code="VALIDATION_ERROR", message="На каждого младенца без места нужен отдельный взрослый сопровождающий", status_code=400)
            if criteria.get("passengers") is not None and criteria["passengers"] != sum(counts.get(key, 0) for key in keys):
                raise ApiError(code="VALIDATION_ERROR", message="Количество пассажиров не соответствует составу", status_code=400)
        if not has_service_action(request.user, kind, "search"):
            raise ApiError(
                code="SERVICE_KIND_FORBIDDEN", message=f"Нет доступа к поиску {kind}", status_code=403
            )
        order = None
        if order_id := request.data.get("order"):
            order = get_order_or_404(request.user, order_id)
        from services.search_reuse import flight_routing_stamp, reusable_flight_search

        # Serialize only requests from the same operator to avoid double-click races.
        with transaction.atomic():
            type(request.user).objects.select_for_update().get(pk=request.user.pk)
            stamp = flight_routing_stamp(request.user.tenant_id) if kind == "avia" else None
            if kind == "avia" and not request.data.get("refresh"):
                existing = reusable_flight_search(user=request.user, order=order, criteria=criteria, stamp=stamp)
                if existing:
                    return Response({"search_id": str(existing.id), "job_id": str(existing.job_id), "reused": True}, status=http.HTTP_202_ACCEPTED)
            session = SearchSession.objects.create(
                tenant_id=request.user.tenant_id, user=request.user, order=order, kind=kind,
                criteria=criteria, created_by=request.user,
            )
            job = enqueue("services.search", {"session_id": str(session.id), **({"routing_stamp": stamp} if stamp else {})}, request=request)
            session.job = job
            session.save(update_fields=["job"])
        return Response({"search_id": str(session.id), "job_id": str(job.id)}, status=http.HTTP_202_ACCEPTED)


def _get_session(request, search_id) -> SearchSession:
    session = SearchSession.objects.filter(pk=search_id, tenant_id=request.user.tenant_id).first()
    if session is None:
        raise ApiError(code="NOT_FOUND", message="Поисковая сессия не найдена", status_code=404)
    return session


class SearchDetailView(APIView):
    permission_classes = [require("services.search")]

    def get(self, request, search_id):
        session = _get_session(request, search_id)
        return Response(SearchSessionSerializer(session).data)


class SearchCancelView(APIView):
    permission_classes = [require("services.search")]

    def post(self, request, search_id):
        session = _get_session(request, search_id)
        if session.status in (SearchSession.Status.PENDING, SearchSession.Status.RUNNING):
            session.status = SearchSession.Status.CANCELLED
            session.save(update_fields=["status"])
        return Response(SearchSessionSerializer(session).data)


class SearchOfferFiltersSerializer(serializers.Serializer):
    sort = serializers.ChoiceField(choices=["best", "cheap", "fast", "early"], default="best")
    max_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False)
    supplier = serializers.UUIDField(required=False)


class SearchOffersView(GenericAPIView):
    permission_classes = [require("services.search")]
    pagination_class = DefaultPagination

    def get(self, request, search_id):
        session = _get_session(request, search_id)
        qs = session.offers.all()
        filters = SearchOfferFiltersSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data
        if "max_price" in params:
            qs = qs.filter(price_amount__lte=params["max_price"])
        if supplier := params.get("supplier"):
            qs = qs.filter(supplier_id=supplier)
        sort = params["sort"]
        if sort == "fast" and session.kind in ("avia", "rail"):
            from services.offer_sorting import offer_duration_minutes

            # Rank before pagination; do not load large provider snapshots to sort.
            rows = sorted(qs.values_list("id", "itinerary", "price_amount"),
                          key=lambda row: (offer_duration_minutes(row[1]), row[2], str(row[0])))
            ranking = Case(*(When(pk=row[0], then=index) for index, row in enumerate(rows)),
                           default=len(rows), output_field=IntegerField())
            qs = qs.order_by(ranking, "id")
        elif sort == "early":
            qs = qs.order_by("created_at", "id")
        else:
            qs = qs.order_by("price_amount", "id")
        page = self.paginate_queryset(qs)
        response = self.get_paginated_response(ServiceOfferSerializer(page, many=True).data)
        response.data["session_status"] = session.status
        response.data["freshness"] = session.expires_at
        return response


def _get_offer(request, offer_id) -> ServiceOffer:
    offer = ServiceOffer.objects.filter(pk=offer_id, tenant_id=request.user.tenant_id).first()
    if offer is None:
        raise ApiError(code="NOT_FOUND", message="Предложение не найдено", status_code=404)
    return offer


class OfferRevalidateView(APIView):
    permission_classes = [require("services.search")]

    def post(self, request, offer_id):
        offer = _get_offer(request, offer_id)
        ctx = AdapterContext(tenant_id=request.user.tenant_id, supplier_id=offer.supplier_id)
        try:
            adapter = get_adapter(offer.provider_adapter or "mock")
            result = adapter.revalidate(ctx, offer.raw_snapshot or {})
            from services.revalidation import update_offer

            update_offer(offer, result)
        except AdapterError as exc:
            raise ApiError(code=exc.code, message=str(exc), status_code=502) from None
        return Response({"offer": ServiceOfferSerializer(offer).data, "revalidation": {k: v for k, v in result.items() if k != "snapshot"}})


class OfferFareRulesView(APIView):
    permission_classes = [require("services.search")]

    def get(self, request, offer_id):
        offer = _get_offer(request, offer_id)
        ctx = AdapterContext(tenant_id=request.user.tenant_id, supplier_id=offer.supplier_id)
        try:
            adapter = get_adapter(offer.provider_adapter or "mock")
            rules = adapter.fare_rules(ctx, offer.raw_snapshot or {})
        except AdapterError as exc:
            # A required preflight is a recoverable offer-state conflict,
            # not a failure of the upstream gateway.
            status_code = 409 if exc.code == "PREFLIGHT_REQUIRED" else 502
            raise ApiError(code=exc.code, message=str(exc), status_code=status_code) from None
        return Response({"fare_rules": rules})


class OfferCompareView(APIView):
    permission_classes = [require("services.search")]

    def post(self, request):
        ids = request.data.get("offer_ids", [])
        if not isinstance(ids, list) or not 2 <= len(ids) <= 5:
            raise ApiError(code="VALIDATION_ERROR", message="Сравнение: от 2 до 5 offer_ids", status_code=400)
        offers = list(ServiceOffer.objects.filter(pk__in=ids, tenant_id=request.user.tenant_id))
        if len(offers) != len(ids):
            raise ApiError(code="NOT_FOUND", message="Часть предложений не найдена", status_code=404)
        return Response({"offers": ServiceOfferSerializer(offers, many=True).data})


class OrderServicesView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination

    def get(self, request, order_id):
        order = get_order_or_404(request.user, order_id)
        qs = order.services.select_related("supplier", "order").prefetch_related("order__participants").order_by("created_at")
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(OrderServiceSerializer(page, many=True, context={"request": request}).data)

    def post(self, request, order_id):
        """Добавляет услугу в заказ: из offer_id (attach) либо вручную."""
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        order = get_order_or_404(request.user, order_id)
        offer_id = request.data.get("offer_id")
        with transaction.atomic():
            if offer_id:
                offer = _get_offer(request, offer_id)
                if offer.expires_at and offer.expires_at < timezone.now():
                    raise ApiError(
                        code="OFFER_EXPIRED",
                        message="Предложение устарело; выполните revalidate",
                        status_code=409,
                    )
                service = OrderService.objects.create(
                    tenant_id=order.tenant_id,
                    order=order,
                    kind=offer.kind,
                    title=_offer_title(offer),
                    supplier=offer.supplier,
                    source=OrderService.Source.MANUAL if offer.is_manual else OrderService.Source.API,
                    currency=offer.price_currency,
                    supplier_cost=(offer.raw_snapshot or {}).get("price", {}).get("amount", offer.price_amount),
                    client_total=offer.price_amount,
                    provider_snapshot=offer.raw_snapshot,
                    policy_compliance=offer.compliance,
                    cancellation_rules=offer.fare,
                    created_by=request.user,
                )
            else:
                serializer = OrderServiceSerializer(data=request.data, context={"request": request})
                serializer.is_valid(raise_exception=True)
                service = serializer.save(
                    tenant_id=order.tenant_id,
                    order=order,
                    source=OrderService.Source.MANUAL,
                    created_by=request.user,
                )
            _sync_service_passengers(
                order=order,
                service=service,
                participant_ids=request.data.get("participants"),
                user=request.user,
            )
            if (service.provider_snapshot or {}).get("provider_adapter") == "ostrovok":
                service.provider_snapshot["booking_user_ip"] = request.META.get("REMOTE_ADDR", "")
                service.save(update_fields=["provider_snapshot"])
            _provider_booking_options(service, request.data)
            emit_event("service.updated", service, payload={"action": "created", "order_id": str(order.id)})
            audit("services.created", actor=request.user, resource=service, request=request)
        return Response(OrderServiceSerializer(service, context={"request": request}).data, status=http.HTTP_201_CREATED)


class ServiceDetailView(APIView):
    permission_classes = [require("orders.view")]

    def get(self, request, service_id):
        service = _get_service(request, service_id)
        return Response(OrderServiceSerializer(service, context={"request": request}).data)

    def patch(self, request, service_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            check_version(service, request.data.get("version"))
            forbidden = set(request.data) & {"order", "status", "source"}
            if forbidden:
                raise ApiError(
                    code="FIELD_NOT_PATCHABLE",
                    message="Заказ, источник и статус услуги меняются отдельными командами",
                    fields={field: ["Используйте командный endpoint"] for field in forbidden},
                    status_code=400,
                )
            serializer = OrderServiceSerializer(service, data=request.data, partial=True, context={"request": request})
            serializer.is_valid(raise_exception=True)
            money_fields = {"client_total", "supplier_cost", "taxes", "agency_fee", "markup", "commission", "discount", "currency"}
            if service.status == "issued" and money_fields.intersection(serializer.validated_data) and not has_permission(request.user, "finance.reconcile"):
                raise ApiError(code="PERMISSION_DENIED", message="Изменение стоимости оформленной услуги доступно бухгалтеру", status_code=403)
            service = serializer.save(updated_by=request.user, version=service.version + 1)
            if service.status == "issued" and money_fields.intersection(serializer.validated_data):
                from finance.accruals import sync_service_obligations
                sync_service_obligations(service, request.user)
            emit_event("service.updated", service, payload={"action": "patched"})
            audit("services.updated", actor=request.user, resource=service, request=request)
        return Response(OrderServiceSerializer(service, context={"request": request}).data)

    def delete(self, request, service_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            if service.status in (OrderService.Status.BOOKED, OrderService.Status.CONFIRMED, OrderService.Status.ISSUED):
                raise ApiError(
                    code="SERVICE_HAS_ACTIVE_BOOKING",
                    message="Услугу с активной бронью или выпиской нельзя удалить без отмены",
                    status_code=409,
                )
            service.archived_at = timezone.now()
            service.updated_by = request.user
            service.version += 1
            service.save(update_fields=["archived_at", "updated_by", "version", "updated_at"])
            emit_event("service.updated", service, payload={"action": "archived"})
            audit("services.archived", actor=request.user, resource=service, request=request)
        return Response(status=http.HTTP_204_NO_CONTENT)


def _offer_title(offer: ServiceOffer) -> str:
    itinerary = offer.itinerary or {}
    if offer.kind == "avia" and itinerary.get("segments"):
        seg = itinerary["segments"][0]
        return f"{seg.get('origin')}–{seg.get('destination')} {seg.get('airline')}{seg.get('flight_number')}"
    if offer.kind == "hotel":
        return itinerary.get("property_name", "Гостиница")
    return itinerary.get("description", offer.kind)


def _get_service(request, service_id) -> OrderService:
    service = OrderService.objects.filter(pk=service_id, tenant_id=request.user.tenant_id, archived_at__isnull=True, order__archived_at__isnull=True).first()
    if service is None:
        raise ApiError(code="NOT_FOUND", message="Услуга не найдена", status_code=404)
    get_order_or_404(request.user, service.order_id)
    return service


def _sync_service_passengers(*, order, service, participant_ids, user) -> list[ServicePassenger]:
    if participant_ids is None:
        participants = list(order.participants.filter(status="active"))
    else:
        if not isinstance(participant_ids, list):
            raise ApiError(
                code="VALIDATION_ERROR",
                message="participants должен быть списком ID участников заказа",
                fields={"participants": ["Ожидается список"]},
                status_code=400,
            )
        participants = list(order.participants.filter(pk__in=participant_ids, status="active"))
        if len(participants) != len(set(map(str, participant_ids))):
            raise ApiError(
                code="VALIDATION_ERROR",
                message="Один или несколько пассажиров не найдены в заказе",
                fields={"participants": ["Проверьте участников заказа"]},
                status_code=400,
            )

    service.passengers.exclude(participant__in=participants).update(status="cancelled", updated_by=user)
    rows = []
    for participant in participants:
        row, created = ServicePassenger.objects.get_or_create(
            tenant_id=order.tenant_id,
            service=service,
            participant=participant,
            defaults={"status": "active", "created_by": user},
        )
        if not created and row.status != "active":
            row.status = "active"
            row.updated_by = user
            row.save(update_fields=["status", "updated_by", "updated_at"])
        rows.append(row)
    return rows


def _parse_deadline(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        parsed_date = parse_date(str(value))
        if parsed_date is not None:
            parsed = datetime.combine(parsed_date, time(hour=18))
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _provider_booking_options(service, data):
    snapshot = dict(service.provider_snapshot or {})
    adapter = get_adapter(snapshot.get("provider_adapter") or "mock")
    if not adapter.requires_revalidation_before_booking or service.kind != "hotel":
        return
    if snapshot.get(adapter.key + "_booking") and any(k in data for k in ("participants", "room_assignments", "special_requests", "hotel_remarks", "hotel_operator_request", "main_guest")):
        raise ApiError(code="BOOKING_LOCKED", message="Состав отправленной брони нельзя менять", status_code=409)
    options = adapter.hotel_booking_options(snapshot)
    rooms = options["rooms"]
    count = sum(r.get("quantity", 1) for r in rooms)
    assignments = data.get("room_assignments")
    if assignments is not None:
        if not isinstance(assignments, dict):
            raise ApiError(code="VALIDATION_ERROR", message="room_assignments должен быть объектом", status_code=400)
        rows = {str(row.participant_id): row for row in service.passengers.filter(status="active")}
        if set(assignments) != set(rows) or any(ref not in [f"room:{i}" for i in range(count)] for ref in assignments.values()):
            raise ApiError(code="GUEST_ROOM_MISMATCH", message="Назначьте каждому гостю доступную комнату", status_code=400)
        for participant, ref in assignments.items():
            row = rows[participant]
            row.room_ref = ref
            row.save(update_fields=["room_ref"])
    if main := data.get("main_guest"):
        main = serializers.UUIDField().run_validation(main)
        if not service.passengers.filter(participant_id=main, status="active").exists():
            raise ApiError(code="GUEST_ROOM_MISMATCH", message="Основной гость не найден", status_code=400)
        snapshot["main_guest"] = str(main)
    if "special_requests" in data:
        remark = data["special_requests"]
        if not isinstance(remark, str) or len(remark) > 2000 or (remark and not options["allows_special_requests"]):
            raise ApiError(code="INVALID_REQUEST", message="Пожелания не поддерживаются тарифом или превышают 2000 символов", status_code=400)
        snapshot["special_requests"] = remark
    if "hotel_operator_request" in data:
        note = data["hotel_operator_request"]
        if adapter.key != "hotelbook" or not isinstance(note, str) or len(note) > 2000:
            raise ApiError(code="INVALID_REQUEST", message="Запрос оператору HBPRO должен быть текстом до 2000 символов", status_code=400)
        snapshot["hotel_operator_request"] = note.strip()
    if "hotel_remarks" in data:
        if adapter.key != "hotelbook":
            raise ApiError(code="INVALID_REMARK", message="Статичные пожелания доступны только для HBPRO", status_code=400)
        from integrations.hotelbook_options import validated_remarks

        try:
            snapshot["hotel_remarks"] = validated_remarks(adapter, AdapterContext(tenant_id=service.tenant_id, supplier_id=service.supplier_id), data["hotel_remarks"])
        except AdapterError as exc:
            raise ApiError(code=exc.code, message=str(exc), status_code=400) from None
    service.provider_snapshot = snapshot
    service.save(update_fields=["provider_snapshot"])


class ServicePassengersView(APIView):
    permission_classes = [require("orders.view")]

    def get(self, request, service_id):
        service = _get_service(request, service_id)
        return Response(OrderServiceSerializer(service, context={"request": request}).data["passengers"])

    def put(self, request, service_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            check_version(service, request.data.get("version"))
            _sync_service_passengers(
                order=service.order,
                service=service,
                participant_ids=request.data.get("participants", []),
                user=request.user,
            )
            _provider_booking_options(service, request.data)
            service.version += 1
            service.updated_by = request.user
            service.save(update_fields=["version", "updated_by", "updated_at"])
            emit_event("service.updated", service, payload={"action": "passengers_changed"})
            audit("services.passengers_changed", actor=request.user, resource=service, request=request)
        return Response(OrderServiceSerializer(service, context={"request": request}).data)


class ServiceManualBookView(APIView):
    permission_classes = [require("orders.change")]

    @idempotent_command("services.manual_book", required=False)
    def post(self, request, service_id):
        if not has_permission(request.user, "services.book"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права services.book", status_code=403)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            if not has_service_action(request.user, service.kind, "book"):
                raise ApiError(
                    code="SERVICE_KIND_FORBIDDEN",
                    message=f"Нет доступа к book для {service.kind}",
                    status_code=403,
                )
            check_version(service, request.data.get("version"))
            from offers.booking_guard import require_proposal_approval

            require_proposal_approval(service)
            _require_provider_workflow(service, OrderService.Status.BOOKED)
            if service.status not in (OrderService.Status.PROPOSED, OrderService.Status.APPROVAL):
                raise TransitionForbiddenError(
                    code="SERVICE_STATUS_TRANSITION_FORBIDDEN",
                    message=f"Бронирование из {service.status} запрещено",
                    details={"current_status": service.status, "allowed": ["booked"]},
                )
            supplier_reference = str(request.data.get("supplier_reference") or request.data.get("pnr") or request.data.get("booking_number") or "").strip()
            if not supplier_reference:
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message="Укажите supplier_reference, PNR или booking_number",
                    fields={"supplier_reference": ["Обязательное поле для ручного бронирования"]},
                    status_code=400,
                )
            old_status = service.status
            payment_deadline = _parse_deadline(request.data.get("payment_deadline"))
            service.status = OrderService.Status.BOOKED
            service.external_id = supplier_reference
            if payment_deadline:
                service.payment_deadline = payment_deadline
            snapshot = service.provider_snapshot or {}
            snapshot["manual_booking"] = {
                "supplier_reference": supplier_reference,
                "pnr": request.data.get("pnr", ""),
                "booking_number": request.data.get("booking_number", ""),
                "payment_deadline": str(payment_deadline) if payment_deadline else "",
                "comment": request.data.get("comment", ""),
                "booked_at": timezone.now().isoformat(),
                "booked_by": str(request.user.id),
            }
            service.provider_snapshot = snapshot
            service.version += 1
            service.updated_by = request.user
            service.save(
                update_fields=[
                    "status",
                    "external_id",
                    "payment_deadline",
                    "provider_snapshot",
                    "version",
                    "updated_by",
                    "updated_at",
                ]
            )
            if payment_deadline:
                from orders.models import OrderTask

                OrderTask.objects.create(
                    tenant_id=service.tenant_id,
                    order=service.order,
                    title=f"Контроль оплаты услуги: {service.title}",
                    description=f"Ручная бронь {supplier_reference}",
                    due_at=payment_deadline,
                    priority="normal",
                    created_by=request.user,
                )
            emit_event("service.updated", service, payload={"action": "manual_booked"})
            event = audit(
                "services.manual_booked",
                actor=request.user,
                resource=service,
                request=request,
                reason=str(request.data.get("comment", "")),
                before={"status": old_status},
                after={"status": service.status, "supplier_reference": supplier_reference},
            )
        data = OrderServiceSerializer(service, context={"request": request}).data
        data["audit_event_id"] = str(event.id)
        return Response(data)


class ServiceManualIssueView(APIView):
    permission_classes = [require("orders.change")]

    @idempotent_command("services.manual_issue", required=False)
    def post(self, request, service_id):
        if not has_permission(request.user, "services.issue"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права services.issue", status_code=403)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            if not has_service_action(request.user, service.kind, "issue"):
                raise ApiError(
                    code="SERVICE_KIND_FORBIDDEN",
                    message=f"Нет доступа к issue для {service.kind}",
                    status_code=403,
                )
            check_version(service, request.data.get("version"))
            _require_provider_workflow(service, OrderService.Status.ISSUED)
            if service.status not in (OrderService.Status.BOOKED, OrderService.Status.CONFIRMED):
                raise TransitionForbiddenError(
                    code="SERVICE_STATUS_TRANSITION_FORBIDDEN",
                    message=f"Выписка из {service.status} запрещена",
                    details={"current_status": service.status, "allowed": ["issued"]},
                )
            document_number = str(
                request.data.get("ticket_number") or request.data.get("voucher_number") or request.data.get("document_number") or ""
            ).strip()
            if not document_number:
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message="Укажите номер билета или ваучера",
                    fields={"document_number": ["Обязательное поле для ручной выписки"]},
                    status_code=400,
                )
            old_status = service.status
            snapshot = service.provider_snapshot or {}
            issues = list(snapshot.get("manual_issues", []))
            issues.append(
                {
                    "document_number": document_number,
                    "issued_at": request.data.get("issued_at") or timezone.now().isoformat(),
                    "participant": request.data.get("participant"),
                    "amount": request.data.get("amount"),
                    "currency": request.data.get("currency") or service.currency,
                    "comment": request.data.get("comment", ""),
                    "file": request.data.get("file", ""),
                    "issued_by": str(request.user.id),
                }
            )
            snapshot["manual_issues"] = issues
            service.provider_snapshot = snapshot
            service.status = OrderService.Status.ISSUED
            service.version += 1
            service.updated_by = request.user
            service.save(update_fields=["status", "provider_snapshot", "version", "updated_by", "updated_at"])
            from finance.accruals import sync_service_obligations
            sync_service_obligations(service, request.user)
            emit_event("service.updated", service, payload={"action": "manual_issued"})
            event = audit(
                "services.manual_issued",
                actor=request.user,
                resource=service,
                request=request,
                reason=str(request.data.get("comment", "")),
                before={"status": old_status},
                after={"status": service.status, "document_number": document_number},
            )
        data = OrderServiceSerializer(service, context={"request": request}).data
        data["audit_event_id"] = str(event.id)
        return Response(data)


class ServiceTransitionView(APIView):
    permission_classes = [require("orders.change")]

    @idempotent_command("services.transition", required=False)
    def post(self, request, service_id):
        target = str(request.data.get("target_status", ""))
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            check_version(service, request.data.get("version"))
            allowed = SERVICE_TRANSITIONS.get(service.status, set())
            if target not in allowed:
                raise TransitionForbiddenError(
                    code="SERVICE_STATUS_TRANSITION_FORBIDDEN",
                    message=f"Переход из {service.status} в {target} запрещён",
                    details={"current_status": service.status, "allowed": sorted(allowed)},
                )
            _require_provider_workflow(service, target)
            action_map = {
                "booked": "book",
                "issued": "issue",
                "refund_in_progress": "refund",
                "cancelled": "cancel",
            }
            if action := action_map.get(target):
                if not has_permission(request.user, f"services.{action}"):
                    raise ApiError(
                        code="PERMISSION_DENIED", message=f"Нет права services.{action}", status_code=403
                    )
                if not has_service_action(request.user, service.kind, action):
                    raise ApiError(
                        code="SERVICE_KIND_FORBIDDEN",
                        message=f"Нет доступа к {action} для {service.kind}",
                        status_code=403,
                    )

            if target == "issued" and service.source == OrderService.Source.API and not service.external_id:
                raise ApiError(
                    code="ISSUE_REQUIRES_PROVIDER_RESULT",
                    message="Выписка API-услуги выполняется через booking workflow",
                    status_code=409,
                )
            old_status = service.status
            service.status = target
            service.version += 1
            service.updated_by = request.user
            service.save(update_fields=["status", "version", "updated_by", "updated_at"])
            if target == "issued":
                from finance.accruals import sync_service_obligations
                sync_service_obligations(service, request.user)
            elif target == "cancelled":
                from finance.accruals import cancel_service_obligations
                cancel_service_obligations(service, request.user)
            emit_event(
                "service.updated",
                service,
                payload={"action": "status_changed", "from": old_status, "to": target},
            )
            event = audit(
                "services.status_changed",
                actor=request.user,
                resource=service,
                request=request,
                reason=str(request.data.get("reason", "")),
                before={"status": old_status},
                after={"status": target},
            )
        data = OrderServiceSerializer(service, context={"request": request}).data
        data["audit_event_id"] = str(event.id)
        return Response(data)


class ServiceActionView(APIView):
    permission_classes = [require("orders.change")]
    target_status = None
    action_name = ""

    @idempotent_command("services.action", required=False)
    def post(self, request, service_id):
        if not self.target_status:
            raise ApiError(code="VALIDATION_ERROR", message="Не задан target_status", status_code=400)
        with transaction.atomic():
            service = OrderService.objects.select_for_update().get(pk=_get_service(request, service_id).pk)
            check_version(service, request.data.get("version"))
            allowed = SERVICE_TRANSITIONS.get(service.status, set())
            if self.target_status not in allowed:
                raise TransitionForbiddenError(
                    code="SERVICE_STATUS_TRANSITION_FORBIDDEN",
                    message=f"Переход из {service.status} в {self.target_status} запрещён",
                    details={"current_status": service.status, "allowed": sorted(allowed)},
                )
            if self.action_name and not has_permission(request.user, f"services.{self.action_name}"):
                raise ApiError(
                    code="PERMISSION_DENIED",
                    message=f"Нет права services.{self.action_name}",
                    status_code=403,
                )
            if self.action_name and not has_service_action(request.user, service.kind, self.action_name):
                raise ApiError(
                    code="SERVICE_KIND_FORBIDDEN",
                    message=f"Нет доступа к {self.action_name} для {service.kind}",
                    status_code=403,
                )
            if self.target_status == OrderService.Status.ISSUED and service.source == OrderService.Source.API and not service.external_id:
                raise ApiError(
                    code="ISSUE_REQUIRES_PROVIDER_RESULT",
                    message="Выписка API-услуги выполняется через booking workflow",
                    status_code=409,
                )
            if self.target_status == OrderService.Status.BOOKED:
                from offers.booking_guard import require_proposal_approval

                require_proposal_approval(service)
            _require_provider_workflow(service, self.target_status)
            old_status = service.status
            service.status = self.target_status
            service.version += 1
            service.updated_by = request.user
            service.save(update_fields=["status", "version", "updated_by", "updated_at"])
            emit_event(
                "service.updated",
                service,
                payload={"action": self.action_name or "transition", "from": old_status, "to": service.status},
            )
            event = audit(
                f"services.{self.action_name or 'transition'}",
                actor=request.user,
                resource=service,
                request=request,
                reason=str(request.data.get("reason", "")),
                before={"status": old_status},
                after={"status": service.status},
            )
        data = OrderServiceSerializer(service, context={"request": request}).data
        data["audit_event_id"] = str(event.id)
        return Response(data)


class ServiceBookView(ServiceActionView):
    target_status = OrderService.Status.BOOKED
    action_name = "book"


class ServiceIssueView(ServiceActionView):
    target_status = OrderService.Status.ISSUED
    action_name = "issue"


class ServiceCancelView(ServiceActionView):
    target_status = OrderService.Status.CANCELLED
    action_name = "cancel"

    @idempotent_command("services.provider_cancel", required=False)
    def post(self, request, service_id):
        service = _get_service(request, service_id)
        if service.source != "api" or not adapter_for_service(service).requires_revalidation_before_booking:
            return super().post(request, service_id)
        if not has_permission(request.user, "services.cancel") or not has_service_action(request.user, service.kind, "cancel"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права отмены гостиницы", status_code=403)
        check_version(service, request.data.get("version"))
        from booking.models import BookingWorkflowItem

        item = service.workflow_items.filter(status=BookingWorkflowItem.Status.BOOKED).select_related("workflow").first()
        if item is None:
            raise ApiError(code="BOOKING_STATUS_REQUIRED", message="Сначала проверьте статус брони через booking workflow", status_code=409)
        job = enqueue("booking.compensate", {"workflow_id": str(item.workflow_id), "service_ids": [str(service.id)]}, request=request)
        return Response({"job_id": str(job.id), "workflow_id": str(item.workflow_id)}, status=http.HTTP_202_ACCEPTED)


class ServiceRevalidateView(APIView):
    permission_classes = [require("services.search")]

    def post(self, request, service_id):
        service = _get_service(request, service_id)
        snapshot = service.provider_snapshot or {}
        try:
            adapter = adapter_for_service(service)
            result = adapter.revalidate(AdapterContext(tenant_id=request.user.tenant_id, supplier_id=service.supplier_id), snapshot)
            from services.revalidation import update_service

            update_service(service, result)
        except AdapterError as exc:
            raise ApiError(code=exc.code, message=str(exc), status_code=502) from None
        return Response({"service": OrderServiceSerializer(service, context={"request": request}).data, "revalidation": {k: v for k, v in result.items() if k != "snapshot"}})


class ServiceExtrasView(APIView):
    permission_classes = [require("orders.view")]

    def get(self, request, service_id):
        service = _get_service(request, service_id)
        return Response(ServiceExtraSerializer(service.extras.all(), many=True).data)

    def post(self, request, service_id):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        service = _get_service(request, service_id)
        serializer = ServiceExtraSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        extra = serializer.save(tenant_id=service.tenant_id, service=service, created_by=request.user)
        emit_event("service.updated", service, payload={"action": "extra_added"})
        return Response(ServiceExtraSerializer(extra).data, status=http.HTTP_201_CREATED)


class ServiceExtraCatalogView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination
    serializer_class = ServiceExtraCatalogSerializer

    def get(self, request):
        qs = ServiceExtraCatalogItem.objects.filter(
            tenant_id=request.user.tenant_id,
            archived_at__isnull=True,
        )
        if kind := request.query_params.get("kind"):
            qs = qs.filter(kind=kind)
        page = self.paginate_queryset(qs.order_by("kind", "name"))
        return self.get_paginated_response(ServiceExtraCatalogSerializer(page, many=True).data)

    def post(self, request):
        if not has_permission(request.user, "orders.change"):
            raise ApiError(code="PERMISSION_DENIED", message="Нет права orders.change", status_code=403)
        serializer = ServiceExtraCatalogSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        item = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user)
        audit("services.extra_catalog_created", actor=request.user, resource=item, request=request)
        return Response(ServiceExtraCatalogSerializer(item).data, status=http.HTTP_201_CREATED)


class ServiceResponsibleView(APIView):
    permission_classes = [require("orders.reassign", "orders.change")]

    def put(self, request, service_id):
        from accounts.models import User

        service = _get_service(request, service_id)
        user = User.objects.filter(
            pk=request.data.get("responsible"), tenant_id=request.user.tenant_id, status=User.Status.ACTIVE
        ).first()
        if user is None:
            raise ApiError(code="VALIDATION_ERROR", message="Пользователь не найден", status_code=400)
        previous = service.responsible
        service.responsible = user
        service.version += 1
        service.updated_by = request.user
        service.save(update_fields=["responsible", "version", "updated_by", "updated_at"])
        audit(
            "services.responsible_changed",
            actor=request.user,
            resource=service,
            request=request,
            before={"responsible": str(previous.pk) if previous else None},
            after={"responsible": str(user.pk)},
        )
        return Response(OrderServiceSerializer(service, context={"request": request}).data)


class ManualOfferCreateView(APIView):
    """Ручной вариант от поставщика — тот же нормализованный ServiceOffer (ТЗ §9.4)."""

    permission_classes = [require("services.search")]

    def post(self, request):
        kind = str(request.data.get("kind", ""))
        itinerary = request.data.get("itinerary")
        price = request.data.get("price", {})
        if not kind or not isinstance(itinerary, dict) or "amount" not in price:
            raise ApiError(
                code="VALIDATION_ERROR",
                message="Нужны kind, itinerary и price{amount, currency}",
                status_code=400,
            )
        supplier = None
        if supplier_id := request.data.get("supplier"):
            from suppliers.models import Supplier

            supplier = Supplier.objects.filter(pk=supplier_id, tenant_id=request.user.tenant_id).first()
        offer = ServiceOffer.objects.create(
            tenant_id=request.user.tenant_id,
            kind=kind,
            supplier=supplier,
            is_manual=True,
            itinerary=itinerary,
            fare=request.data.get("fare"),
            price_amount=price["amount"],
            price_currency=price.get("currency", "USD"),
            availability="manual",
            created_by=request.user,
        )
        audit("services.manual_offer_created", actor=request.user, resource=offer, request=request)
        return Response(ServiceOfferSerializer(offer).data, status=http.HTTP_201_CREATED)


def _require_provider_workflow(service, target):
    if service.source == "api" and target in ("booked", "confirmed", "issued", "cancelled") and adapter_for_service(service).requires_revalidation_before_booking:
        raise ApiError(code="BOOKING_WORKFLOW_REQUIRED", message="API-бронь поставщика изменяется через booking workflow", status_code=409)
