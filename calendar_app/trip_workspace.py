from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import has_permission, require
from calendar_app.models import Trip, TripOrder
from common.audit import audit
from common.errors import ApiError
from common.locking import check_version
from common.models import AuditEvent
from common.pagination import DefaultPagination
from documents.selectors import documents_visible_to
from orders.models import Order
from orders.selectors import orders_visible_to
from services.models import OrderService
from services.travel_presentation import service_booking_reference, service_fare, service_itinerary


def trip_orders(trip):
    return Order.objects.filter(tenant_id=trip.tenant_id).filter(Q(trip_links__trip=trip) | Q(pk=trip.order_id)).distinct()


def trips_visible_to(user):
    visible = orders_visible_to(user).filter(archived_at__isnull=True)
    hidden_links = TripOrder.objects.filter(trip_id=OuterRef('pk')).exclude(order__in=visible)
    qs = Trip.objects.filter(tenant_id=user.tenant_id).annotate(hidden_order=Exists(hidden_links)).filter(hidden_order=False)
    qs = qs.filter(Q(order__isnull=True) | Q(order__in=visible))
    if not (has_permission(user, 'orders.reassign') or has_permission(user, 'finance.view') or has_permission(user, 'users.manage')):
        qs = qs.filter(Q(order__isnull=False) | Q(order_links__isnull=False) | Q(created_by=user) | Q(responsible=user))
    return qs.distinct()


def get_trip(user, trip_id, *, archived=False):
    trip = trips_visible_to(user).filter(pk=trip_id, archived_at__isnull=not archived).first()
    if trip is None:
        raise ApiError(code='NOT_FOUND', message='Поездка не найдена', status_code=404)
    return trip


def trip_dates(trip):
    orders = trip_orders(trip).filter(archived_at__isnull=True)
    services = OrderService.objects.filter(order__in=orders, archived_at__isnull=True).exclude(status__in=['cancelled', 'refunded', 'failed'])
    starts = [s.starts_at or s.ends_at for s in services if s.starts_at or s.ends_at]
    ends = [s.ends_at or s.starts_at for s in services if s.ends_at or s.starts_at]
    for order in orders:
        if order.planned_start:
            starts.append(timezone.make_aware(datetime.combine(order.planned_start, time.min)))
        if order.planned_end:
            ends.append(timezone.make_aware(datetime.combine(order.planned_end, time.max)))
    return min(starts) if starts else None, max(ends) if ends else None


def sync_trip_dates(trip):
    starts, ends = trip_dates(trip)
    Trip.objects.filter(pk=trip.pk).update(starts_at=starts, ends_at=ends, computed_at=timezone.now())
    trip.starts_at, trip.ends_at = starts, ends


def trip_data(trip, user, *, detail=True):
    orders = list(trip_orders(trip).filter(archived_at__isnull=True).select_related('client_company', 'client_person', 'operator'))
    services = list(OrderService.objects.filter(tenant_id=user.tenant_id, order__in=orders, archived_at__isnull=True).select_related('supplier').order_by('starts_at', 'id'))
    totals = defaultdict(lambda: Decimal('0'))
    for service in services:
        if service.client_total is not None and service.status not in {'cancelled', 'refunded', 'failed'}:
            totals[service.currency] += service.client_total
    starts, ends = trip_dates(trip)
    result = {
        'id': str(trip.pk), 'title': trip.title, 'description': trip.description, 'status': trip.status,
        'responsible': str(trip.responsible_id) if trip.responsible_id else None,
        'responsible_name': (trip.responsible.get_full_name() or trip.responsible.email) if trip.responsible_id else '',
        'version': trip.version, 'starts_at': starts, 'ends_at': ends, 'archived_at': trip.archived_at,
        'orders_count': len(orders), 'services_count': len(services),
        'client_name': str(orders[0].client_company) if orders and orders[0].client_company_id else orders[0].client_person.full_name if orders and orders[0].client_person_id else '',
        'totals_by_currency': {currency: str(amount) for currency, amount in totals.items()},
        'orders': [{'id': str(o.pk), 'number': o.number, 'status': o.status, 'operator': str(o.operator_id) if o.operator_id else None} for o in orders],
    }
    if not detail:
        return result
    participants = [p for order in orders for p in order.participants.filter(status='active', archived_at__isnull=True).select_related('person')]
    result['participants'] = [{'id': str(p.pk), 'order': str(p.order_id), 'person': str(p.person_id) if p.person_id else None, 'name': p.person.full_name if p.person_id else (p.guest_snapshot or {}).get('name') or (p.guest_snapshot or {}).get('full_name', ''), 'role': p.role} for p in participants]
    result['services'] = [{
        'id': str(s.pk), 'order': str(s.order_id), 'kind': s.kind, 'title': s.title, 'status': s.status,
        'starts_at': s.starts_at, 'ends_at': s.ends_at, 'supplier_name': s.supplier.name if s.supplier_id else '',
        'currency': s.currency, 'client_total': str(s.client_total) if s.client_total is not None else None,
        'itinerary': service_itinerary(s.provider_snapshot), 'fare': service_fare(s.provider_snapshot, s.cancellation_rules),
        'booking_reference': service_booking_reference(s), 'external_id': s.external_id,
        'ticketed': s.status in {'issued', 'refund_in_progress', 'refunded'},
        'payment_deadline': s.payment_deadline,
        'ticketing_deadline': s.ticketing_deadline, 'responsible': str(s.responsible_id) if s.responsible_id else None,
        'participant_ids': [str(p.participant_id) for p in s.passengers.filter(status='active')],
    } for s in services]
    result['documents'] = list(documents_visible_to(user).filter(Q(order__in=orders) | Q(service__in=services)).values('id', 'title', 'kind', 'order', 'current_version')) if has_permission(user, 'documents.view') else []
    result['tasks'] = [dict(row) for row in orders_tasks(orders).values('id', 'order_id', 'title', 'status', 'due_at', 'assignee_id')]
    result['finance'] = None
    if has_permission(user, 'finance.view'):
        from finance.models import FinancialObligation
        debt = defaultdict(lambda: Decimal('0'))
        for row in FinancialObligation.objects.filter(tenant_id=user.tenant_id, order__in=orders, archived_at__isnull=True, status__in=['open', 'partial'], direction='client_receivable'):
            debt[row.currency] += row.outstanding_amount
        result['finance'] = {'debt_by_currency': {key: str(value) for key, value in debt.items()}}
    return result


def orders_tasks(orders):
    from orders.models import OrderTask
    return OrderTask.objects.filter(order__in=orders, archived_at__isnull=True).order_by('due_at', 'id')


class TripInput(serializers.Serializer):
    title = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(allow_blank=True, required=False)
    orders = serializers.ListField(child=serializers.UUIDField(), required=False, allow_empty=True, max_length=100)
    responsible = serializers.UUIDField(required=False, allow_null=True)
    status = serializers.ChoiceField(choices=Trip.Status.choices, required=False)
    version = serializers.IntegerField(required=False)


def save_trip(request, data, trip=None):
    user = request.user
    if trip:
        check_version(trip, data.get('version'))
    if 'responsible' in data and data['responsible'] and not User.objects.filter(pk=data['responsible'], tenant_id=user.tenant_id, status='active', archived_at__isnull=True).exists():
        raise serializers.ValidationError({'responsible': 'Сотрудник недоступен'})
    ids = data.get('orders', [o.pk for o in trip_orders(trip)] if trip else [])
    if len(ids) != len(set(ids)):
        raise serializers.ValidationError({'orders': 'Заказы не должны повторяться'})
    # Lock parent orders to serialize membership edits and order archiving.
    orders = list(orders_visible_to(user).filter(pk__in=ids, archived_at__isnull=True).select_for_update().order_by('id'))
    if len(orders) != len(ids):
        raise serializers.ValidationError({'orders': 'Один или несколько заказов недоступны'})
    customers = {(o.client_company_id, o.client_person_id) for o in orders}
    if len(customers) > 1:
        raise serializers.ValidationError({'orders': 'Объединять можно заказы одного клиента или компании'})
    if data.get('status') == 'completed' and any(o.status not in {'completed', 'cancelled'} for o in orders):
        raise ApiError(code='TRIP_HAS_OPEN_ORDERS', message='Сначала завершите заказы поездки', status_code=409)
    created = trip is None
    if created:
        if not data.get('title'):
            raise serializers.ValidationError({'title': 'Укажите название поездки'})
        trip = Trip(tenant_id=user.tenant_id, created_by=user, responsible=user)
    for field in ('title', 'description', 'status'):
        if field in data:
            setattr(trip, field, data[field])
    if 'responsible' in data:
        trip.responsible_id = data['responsible']
    trip.order = orders[0] if orders else None
    trip.updated_by = user
    if not created:
        trip.version += 1
    trip.save()
    trip.order_links.exclude(order_id__in=ids).delete()
    for order in orders:
        TripOrder.objects.get_or_create(trip=trip, order=order, defaults={'tenant_id': user.tenant_id, 'created_by': user})
    sync_trip_dates(trip)
    audit('trip.created' if created else 'trip.updated', actor=user, resource=trip, request=request, after={'orders': [str(value) for value in ids], 'status': trip.status, 'title': trip.title})
    return trip


class TravelTripListView(GenericAPIView):
    permission_classes = [require('orders.view')]
    pagination_class = DefaultPagination

    def get(self, request):
        archived = request.query_params.get('archived') == 'true'
        qs = trips_visible_to(request.user).filter(archived_at__isnull=not archived).select_related('responsible')
        if query := request.query_params.get('q', '').strip():
            qs = qs.filter(Q(title__icontains=query) | Q(orders__number__icontains=query) | Q(order__number__icontains=query)).distinct()
        if state := request.query_params.get('status'):
            qs = qs.filter(status=state)
        page = self.paginate_queryset(qs.order_by('-created_at', 'id'))
        return self.get_paginated_response([trip_data(t, request.user, detail=False) for t in page])

    @transaction.atomic
    def post(self, request):
        if not has_permission(request.user, 'orders.create'):
            raise ApiError(code='PERMISSION_DENIED', message='Нет права создания поездки', status_code=403)
        serializer = TripInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        trip = save_trip(request, serializer.validated_data)
        return Response(trip_data(trip, request.user), status=201)


class TravelTripDetailView(APIView):
    permission_classes = [require('orders.view')]

    def get(self, request, trip_id):
        return Response(trip_data(get_trip(request.user, trip_id), request.user))

    @transaction.atomic
    def patch(self, request, trip_id):
        if not has_permission(request.user, 'orders.change'):
            raise ApiError(code='PERMISSION_DENIED', message='Нет права изменения поездки', status_code=403)
        trip = get_trip(request.user, trip_id)
        trip = Trip.objects.select_for_update().get(pk=trip.pk)
        serializer = TripInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        trip = save_trip(request, serializer.validated_data, trip)
        return Response(trip_data(trip, request.user))

    @transaction.atomic
    def delete(self, request, trip_id):
        if not has_permission(request.user, 'orders.delete'):
            raise ApiError(code='PERMISSION_DENIED', message='Нет права архивирования', status_code=403)
        trip = get_trip(request.user, trip_id)
        trip = Trip.objects.select_for_update().get(pk=trip.pk)
        check_version(trip, request.data.get('version'))
        trip.archived_at, trip.updated_by = timezone.now(), request.user
        trip.version += 1
        trip.save()
        audit('trip.archived', actor=request.user, resource=trip, request=request)
        return Response(status=204)


class TravelTripRestoreView(APIView):
    permission_classes = [require('orders.change')]

    @transaction.atomic
    def post(self, request, trip_id):
        trip = get_trip(request.user, trip_id, archived=True)
        trip = Trip.objects.select_for_update().get(pk=trip.pk)
        check_version(trip, request.data.get('version'))
        trip.archived_at, trip.updated_by = None, request.user
        trip.version += 1
        trip.save()
        audit('trip.restored', actor=request.user, resource=trip, request=request)
        return Response(trip_data(trip, request.user))


class TravelTripHistoryView(APIView):
    permission_classes = [require('orders.view')]

    def get(self, request, trip_id):
        trip = get_trip(request.user, trip_id)
        orders = trip_orders(trip)
        resources = Q(resource_type='Trip', resource_id=str(trip.pk)) | Q(resource_type='Order', resource_id__in=[str(o.pk) for o in orders])
        resources |= Q(resource_type='OrderService', resource_id__in=[str(i) for i in OrderService.objects.filter(order__in=orders).values_list('id', flat=True)])
        rows = AuditEvent.objects.filter(tenant_id=request.user.tenant_id).filter(resources).select_related('actor').order_by('-occurred_at', 'id')[:200]
        return Response({'results': [{'id': str(row.pk), 'action': row.action, 'actor': row.actor.get_full_name() or row.actor.email if row.actor_id else 'Система', 'occurred_at': row.occurred_at, 'reason': row.reason} for row in rows]})
