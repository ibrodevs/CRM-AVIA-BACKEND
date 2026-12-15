import pytest

from communications.models import ChatThread, Message, OutboundMessageDelivery, ThreadParticipant
from conftest import auth_client
from crm.models import Person
from orders.models import Order

pytestmark = pytest.mark.django_db


def test_thread_transfer_preserves_history_and_never_sends_internal_note(operator_client, operator_user, admin_user, tenant):
    thread = ChatThread.objects.create(tenant=tenant, type='client', title='Обращение', assignee=operator_user, external_channel='email', created_by=operator_user)
    Message.objects.create(tenant=tenant, thread=thread, body='Исходная история', author_user=operator_user)
    url = f'/api/v1/chat/threads/{thread.pk}/transfer/'
    assert operator_client.post(url, {'assignee': str(admin_user.pk)}, format='json').status_code == 400
    response = operator_client.post(url, {'assignee': str(admin_user.pk), 'reason': 'Продолжить подбор'}, format='json')
    assert response.status_code == 200, response.content
    assert response.json()['assignee'] == str(admin_user.pk)
    assert Message.objects.filter(thread=thread).count() == 2
    assert Message.objects.filter(thread=thread, type='system', is_internal=True).exists()
    assert ThreadParticipant.objects.filter(thread=thread, user=admin_user).exists()
    assert OutboundMessageDelivery.objects.count() == 0
    assert auth_client(admin_user).get(f'/api/v1/chat/threads/{thread.pk}/messages/').status_code == 200


def test_chat_does_not_expose_other_operators_order(operator_client, operator_user, admin_user, tenant):
    person = Person.objects.create(tenant=tenant, surname='Тест', given_name='Клиент')
    order = Order.objects.create(tenant=tenant, number='HIDDEN-CHAT', client_person=person, operator=admin_user)
    thread = ChatThread.objects.create(tenant=tenant, type='client', order=order, created_by=admin_user, assignee=admin_user)
    assert operator_client.get(f'/api/v1/chat/threads/{thread.pk}/messages/').status_code == 404
    response = operator_client.post('/api/v1/chat/threads/', {'type': 'client', 'title': 'Обход', 'order': str(order.pk)}, format='json')
    assert response.status_code == 400
    # Deliberately inviting an employee grants the dialogue, not the whole order.
    ThreadParticipant.objects.create(tenant=tenant, thread=thread, user=operator_user)
    assert operator_client.get(f'/api/v1/chat/threads/{thread.pk}/messages/').status_code == 200
    assert operator_client.get(f'/api/v1/orders/{order.pk}/').status_code == 404
