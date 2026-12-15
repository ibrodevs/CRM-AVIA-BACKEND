from datetime import timedelta

import pytest
from django.utils import timezone

from calendar_app.models import Trip
from conftest import make_user
from crm.models import Person
from orders.models import Order
from services.models import OrderService

pytestmark = pytest.mark.django_db


def make_order(tenant, user, person, number):
    return Order.objects.create(tenant=tenant, operator=user, client_person=person, created_by=user, number=number)


def test_multiorder_trip_lifecycle_and_realtime_summary(admin_client, tenant, admin_user, django_capture_on_commit_callbacks):
    person = Person.objects.create(tenant=tenant, surname='Пассажир', given_name='Тест')
    first, second = [make_order(tenant, admin_user, person, str(i)) for i in range(2)]
    now = timezone.now()
    a = OrderService.objects.create(tenant=tenant, order=first, kind='avia', title='Перелёт', status='issued', client_total=100, currency='USD', starts_at=now, ends_at=now + timedelta(hours=2))
    OrderService.objects.create(tenant=tenant, order=second, kind='hotel', title='Отель', status='confirmed', client_total=200, currency='RUB', starts_at=now, ends_at=now + timedelta(days=3))
    response = admin_client.post('/api/v1/travel-trips/', {'title': 'Командировка', 'orders': [str(first.pk), str(second.pk)]}, format='json')
    assert response.status_code == 201, response.content
    body = response.json()
    assert body['orders_count'] == 2
    assert body['totals_by_currency'] == {'USD': '100.00', 'RUB': '200.00'}
    url = f"/api/v1/travel-trips/{body['id']}/"
    assert admin_client.patch(url, {'version': 0, 'title': 'Конфликт'}, format='json').status_code == 409
    a.client_total = 150
    a.starts_at = now - timedelta(days=1)
    with django_capture_on_commit_callbacks(execute=True):
        a.save()
    fresh = admin_client.get(url).json()
    assert fresh['totals_by_currency']['USD'] == '150.00'
    assert Trip.objects.get(pk=body['id']).starts_at == a.starts_at
    assert admin_client.patch(url, {'version': 1, 'status': 'completed'}, format='json').status_code == 409
    changed = admin_client.patch(url, {'version': 1, 'orders': [str(second.pk)]}, format='json')
    assert changed.status_code == 200, changed.content
    assert changed.json()['totals_by_currency'] == {'RUB': '200.00'}
    assert admin_client.get(url + 'history/').json()['results']
    archived = admin_client.delete(url, {'version': 2}, format='json')
    assert archived.status_code == 204
    assert admin_client.get(url).status_code == 404
    assert admin_client.get('/api/v1/travel-trips/?archived=true').json()['count'] == 1
    assert admin_client.post(url + 'restore/', {'version': 3}, format='json').status_code == 200
    assert admin_client.get('/api/v1/calendar/feed/').status_code == 200


def test_trip_access_and_customer_boundaries(operator_client, operator_user, admin_user, tenant, other_tenant):
    person = Person.objects.create(tenant=tenant, surname='Клиент', given_name='Один')
    first = make_order(tenant, operator_user, person, 'OWN')
    hidden = make_order(tenant, admin_user, person, 'HIDDEN')
    body = operator_client.post('/api/v1/travel-trips/', {'title': 'Недоступный', 'orders': [str(hidden.pk)]}, format='json')
    assert body.status_code == 400
    trip = Trip.objects.create(tenant=tenant, order=hidden, title='Скрытая')
    trip.orders.add(first, through_defaults={'tenant_id': tenant.pk})
    assert operator_client.get(f'/api/v1/travel-trips/{trip.pk}/').status_code == 404
    assert operator_client.get(f'/api/v1/trips/{trip.pk}/conflicts/').status_code == 404
    other_person = Person.objects.create(tenant=tenant, surname='Другой', given_name='Клиент')
    different = make_order(tenant, operator_user, other_person, 'DIFFERENT')
    response = operator_client.post('/api/v1/travel-trips/', {'title': 'Смешанный', 'orders': [str(first.pk), str(different.pk)]}, format='json')
    assert response.status_code == 400
    response = operator_client.post('/api/v1/travel-trips/', {'title': 'Повтор', 'orders': [str(first.pk), str(first.pk)]}, format='json')
    assert response.status_code == 400


def test_empty_trip_can_be_created_and_not_disclosed_to_colleague(operator_client, operator_user, admin_client, tenant):
    response = operator_client.post('/api/v1/travel-trips/', {'title': 'План поездки'}, format='json')
    assert response.status_code == 201, response.content
    url = f"/api/v1/travel-trips/{response.json()['id']}/"
    colleague = make_user(tenant, 'trip-colleague@test.local', 'operator')
    from conftest import auth_client
    assert auth_client(colleague).get(url).status_code == 404
    assert admin_client.get(url).status_code == 200
    assert operator_client.get('/api/v1/calendar/feed/').status_code == 200


def test_grouped_calendar_keeps_safe_travel_fields(admin_client, tenant, admin_user):
    person = Person.objects.create(tenant=tenant, surname='Календарь', given_name='Поездка')
    order = make_order(tenant, admin_user, person, 'GROUPED-CALENDAR')
    OrderService.objects.create(tenant=tenant, order=order, title='Рейс', kind='avia', status='booked', starts_at=timezone.now(), provider_snapshot={'itinerary': {'segments': [{'origin': 'MOW', 'destination': 'KZN', 'flight_number': '100'}]}, 'fare': {'cabin': 'economy'}})
    response = admin_client.post('/api/v1/travel-trips/', {'title': 'Группа в календаре', 'orders': [str(order.pk)]}, format='json')
    assert response.status_code == 201
    row = admin_client.get('/api/v1/calendar/feed/').json()['trips'][0]
    assert row['order_status'] == order.status
    assert row['request_type'] == order.request_type
    assert row['services'][0]['itinerary']['segments'][0]['origin'] == 'MOW'
    assert row['services'][0]['fare']['cabin'] == 'economy'
