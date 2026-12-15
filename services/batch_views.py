from decimal import Decimal

from django.db import transaction
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import require
from common.audit import audit
from common.idempotency import idempotent_command
from common.locking import check_version
from common.outbox import emit_event
from orders.models import Order
from orders.selectors import get_order_or_404
from services.views import OrderServiceSerializer, _sync_service_passengers


class PassengerAllocation(serializers.Serializer):
    participant = serializers.UUIDField()
    fare_code = serializers.CharField(max_length=64, allow_blank=True, required=False)
    seat_ref = serializers.CharField(max_length=16, allow_blank=True, required=False)
    room_ref = serializers.CharField(max_length=64, allow_blank=True, required=False)
    price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)


class BatchServicesView(APIView):
    permission_classes = [require('orders.change')]

    @idempotent_command('services.batch_create', required=False)
    @transaction.atomic
    def post(self, request, order_id):
        order = get_order_or_404(request.user, order_id)
        order = Order.objects.select_for_update().get(pk=order.pk)
        check_version(order, request.data.get('version'))
        rows = serializers.ListField(child=serializers.DictField(), min_length=1, max_length=30).run_validation(request.data.get('services'))
        created = []
        for index, row in enumerate(rows):
            if set(row) & {'offer_id', 'status', 'source', 'order', 'external_id'}:
                raise serializers.ValidationError({'services': {index: 'Комплекс создаётся из ручных услуг без внешних идентификаторов'}})
            serializer = OrderServiceSerializer(data=row, context={'request': request})
            serializer.is_valid(raise_exception=True)
            service = serializer.save(tenant_id=order.tenant_id, order=order, source='manual', created_by=request.user)
            assignments = _sync_service_passengers(order=order, service=service, participant_ids=row.get('participants'), user=request.user)
            allocations = PassengerAllocation(data=row.get('allocations', []), many=True)
            allocations.is_valid(raise_exception=True)
            assigned = {item.participant_id: item for item in assignments}
            seen = set()
            for allocation in allocations.validated_data:
                ident = allocation['participant']
                if ident not in assigned or ident in seen:
                    raise serializers.ValidationError({'services': {index: 'Распределение тарифа или места должно относиться к уникальному пассажиру услуги'}})
                seen.add(ident)
                item = assigned[ident]
                for field in ('fare_code', 'seat_ref', 'room_ref', 'price'):
                    if field in allocation:
                        setattr(item, field, allocation[field])
                item.currency = service.currency
                item.save()
            priced = [item.price for item in assignments if item.price is not None]
            if len(priced) == len(assignments) and assignments and service.client_total is not None and sum(priced, Decimal('0')) != service.client_total:
                raise serializers.ValidationError({'services': {index: 'Сумма индивидуальных цен не совпадает со стоимостью услуги'}})
            created.append(service)
            audit('services.created', actor=request.user, resource=service, request=request, after={'batch': True, 'participants': [str(item.participant_id) for item in assignments]})
            emit_event('service.updated', service, payload={'action': 'created', 'order_id': str(order.pk)})
        order.version += 1
        order.updated_by = request.user
        order.save(update_fields=['version', 'updated_by', 'updated_at'])
        audit('order.services_batch_created', actor=request.user, resource=order, request=request, after={'services': [str(service.pk) for service in created]})
        return Response({'order_version': order.version, 'services': OrderServiceSerializer(created, many=True, context={'request': request}).data}, status=201)
