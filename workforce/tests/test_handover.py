from datetime import timedelta

import pytest
from django.utils import timezone

from common.models import AuditEvent, OutboxEvent
from conftest import auth_client, make_user
from crm.models import Person
from orders.models import Order, OrderReassignment, OrderTask
from services.models import OrderService
from workforce.models import Shift, SlaInstance, SlaPolicy

pytestmark = pytest.mark.django_db


def make_order(tenant, user, number='HANDOVER', **extra):
    person = Person.objects.create(tenant=tenant, surname='Тест', given_name='Клиент')
    return Order.objects.create(tenant=tenant, client_person=person, operator=user, number=number, **extra)


def test_close_requires_handover_and_transfers_work_atomically(operator_client, operator_user, admin_user, tenant):
    recipient = make_user(tenant, 'next@test.local', 'operator')
    order = make_order(tenant, operator_user)
    task = OrderTask.objects.create(tenant=tenant, order=order, title='Срочно', assignee=operator_user)
    done = OrderTask.objects.create(tenant=tenant, order=order, title='Готово', assignee=operator_user, status='completed')
    service = OrderService.objects.create(tenant=tenant, order=order, title='Бронь', kind='rail', status='booked', responsible=operator_user, ticketing_deadline=timezone.now() + timedelta(hours=1))
    policy = SlaPolicy.objects.create(tenant=tenant, event_type='order.*', response_minutes=30)
    sla = SlaInstance.objects.create(tenant=tenant, policy=policy, resource_type='Order', resource_id=str(order.pk), assignee=operator_user, started_at=timezone.now(), response_deadline=timezone.now() + timedelta(minutes=30))
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    url = f"/api/v1/shifts/{shift['id']}"
    preview = operator_client.post(f'{url}/preview-close/', {}, format='json')
    assert preview.status_code == 200
    pending = preview.json()['report']['pending']
    assert pending['counts'] == {'orders': 1, 'tasks': 1, 'services': 1, 'sla': 1}
    assert str(recipient.pk) in {row['id'] for row in preview.json()['handover_candidates']}
    blocked = operator_client.post(f'{url}/close/', {}, format='json')
    assert blocked.status_code == 409
    assert blocked.json()['error']['code'] == 'SHIFT_HANDOVER_REQUIRED'
    assert Shift.objects.get(pk=shift['id']).status == 'open'
    response = operator_client.post(f'{url}/close/', {'handover_to': str(recipient.pk), 'handover_comment': 'Проверить выписку до срока'}, format='json')
    assert response.status_code == 200, response.content
    report = response.json()['closing_report']
    assert report['handover']['to_user'] == str(recipient.pk)
    assert report['handover']['comment'] == 'Проверить выписку до срока'
    for obj, field in ((order, 'operator_id'), (task, 'assignee_id'), (service, 'responsible_id'), (sla, 'assignee_id')):
        obj.refresh_from_db()
        assert getattr(obj, field) == recipient.pk
        assert obj.version == 2
    done.refresh_from_db()
    assert done.assignee_id == operator_user.pk
    assert OrderReassignment.objects.filter(order=order, new_operator=recipient).count() == 1
    assert AuditEvent.objects.filter(action='workforce.shift_handover', resource_id=shift['id']).count() == 1
    assert OutboxEvent.objects.filter(event_type='task.assigned', audience_user=recipient).count() == 1
    again = operator_client.post(f'{url}/close/', {'handover_to': str(recipient.pk), 'handover_comment': 'Повтор'}, format='json')
    assert again.status_code == 404
    assert OrderReassignment.objects.filter(order=order).count() == 1
    # Recipient can see the transferred order with normal own-order visibility.
    assert auth_client(recipient).get(f'/api/v1/orders/{order.pk}/').status_code == 200


@pytest.mark.parametrize('target', ['self', 'foreign', 'suspended', 'accountant', 'invalid'])
def test_invalid_recipient_does_not_close_or_move_work(operator_client, operator_user, tenant, other_tenant, target):
    order = make_order(tenant, operator_user)
    if target == 'self':
        recipient_id = str(operator_user.pk)
    elif target == 'invalid':
        recipient_id = 'not-a-uuid'
    else:
        recipient = make_user(other_tenant if target == 'foreign' else tenant, f'{target}@test.local', 'accountant' if target == 'accountant' else 'operator')
        if target == 'suspended':
            recipient.status = 'suspended'
            recipient.save()
        recipient_id = str(recipient.pk)
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    response = operator_client.post(f"/api/v1/shifts/{shift['id']}/close/", {'handover_to': recipient_id, 'handover_comment': 'Передача'}, format='json')
    assert response.status_code == 400, response.content
    order.refresh_from_db()
    assert order.operator_id == operator_user.pk
    assert Shift.objects.get(pk=shift['id']).status == 'open'


def test_comment_required_and_new_work_appears_after_preview(operator_client, operator_user, tenant):
    recipient = make_user(tenant, 'receiver@test.local', 'operator')
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    url = f"/api/v1/shifts/{shift['id']}"
    assert not any(operator_client.post(f'{url}/preview-close/', {}, format='json').json()['report']['pending']['counts'].values())
    make_order(tenant, operator_user)
    response = operator_client.post(f'{url}/close/', {'handover_to': str(recipient.pk)}, format='json')
    assert response.status_code == 400
    assert operator_client.post(f'{url}/close/', {}, format='json').status_code == 409


def test_handover_excludes_archives_and_terminal_work(operator_client, operator_user, tenant):
    make_order(tenant, operator_user, 'DONE', status='completed')
    archived = make_order(tenant, operator_user, 'ARCHIVED', archived_at=timezone.now())
    OrderTask.objects.create(tenant=tenant, order=archived, title='Старая', assignee=operator_user)
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    response = operator_client.post(f"/api/v1/shifts/{shift['id']}/close/", {}, format='json')
    assert response.status_code == 200, response.content
    assert not any(response.json()['closing_report']['pending']['counts'].values())


def test_handover_keeps_colleagues_responsibilities(operator_client, operator_user, admin_user, tenant):
    recipient = make_user(tenant, 'receiver@test.local', 'operator')
    own_order = make_order(tenant, operator_user)
    colleagues_task = OrderTask.objects.create(tenant=tenant, order=own_order, assignee=admin_user, title='Чужая')
    colleague_order = make_order(tenant, admin_user, 'COLLEAGUE')
    own_task = OrderTask.objects.create(tenant=tenant, order=colleague_order, assignee=operator_user, title='Моя')
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    response = operator_client.post(f"/api/v1/shifts/{shift['id']}/close/", {'handover_to': str(recipient.pk), 'handover_comment': 'Продолжить'}, format='json')
    assert response.status_code == 200
    for obj in (colleagues_task, colleague_order, own_task):
        obj.refresh_from_db()
    assert colleagues_task.assignee_id == admin_user.pk
    assert colleague_order.operator_id == admin_user.pk
    assert own_task.assignee_id == recipient.pk


def test_cannot_close_another_users_shift(operator_client, admin_user, tenant):
    shift = Shift.objects.create(tenant=tenant, user=admin_user, started_at=timezone.now())
    assert operator_client.post(f'/api/v1/shifts/{shift.pk}/close/', {}, format='json').status_code == 404


def test_failure_mid_transfer_rolls_back_assignments(operator_client, operator_user, tenant, monkeypatch):
    recipient = make_user(tenant, 'rollback@test.local', 'operator')
    order = make_order(tenant, operator_user)
    OrderTask.objects.create(tenant=tenant, order=order, title='Задача', assignee=operator_user)
    shift = operator_client.post('/api/v1/shifts/start/', {}, format='json').json()
    from common.errors import ApiError

    def fail(*args, **kwargs):
        raise ApiError(code='TEST_FAILURE', message='Откат', status_code=409)

    monkeypatch.setattr('workforce.handover.emit_event', fail)
    response = operator_client.post(f"/api/v1/shifts/{shift['id']}/close/", {'handover_to': str(recipient.pk), 'handover_comment': 'Передача'}, format='json')
    assert response.status_code == 409
    order.refresh_from_db()
    assert order.operator_id == operator_user.pk
    assert Shift.objects.get(pk=shift['id']).status == 'open'
    assert not OrderReassignment.objects.filter(order=order).exists()
    assert not AuditEvent.objects.filter(action='workforce.shift_handover').exists()
