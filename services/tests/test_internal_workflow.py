import pytest

from crm.models import Company, Person, SettlementProfile
from documents.models import Document
from finance.models import FinancialObligation
from orders.models import Order, OrderParticipant, OrderTask
from services.models import OrderService, ServicePassenger
from suppliers.models import Supplier

pytestmark = pytest.mark.django_db


def test_complex_manual_order_passengers_accruals_and_accounting(admin_client, tenant, admin_user, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    company = Company.objects.create(tenant=tenant, legal_name='Корпоративный клиент')
    SettlementProfile.objects.create(tenant=tenant, company=company, mode='credit', credit_days=10)
    supplier = Supplier.objects.create(tenant=tenant, name='Локальный поставщик')
    order = Order.objects.create(tenant=tenant, number='MIXED-001', client_company=company, operator=admin_user)
    adult = Person.objects.create(tenant=tenant, surname='Взрослый', given_name='Пассажир', birth_date='1985-01-01')
    child = Person.objects.create(tenant=tenant, surname='Ребёнок', given_name='Пассажир', birth_date='2020-01-01')
    participants = [OrderParticipant.objects.create(tenant=tenant, order=order, person=person) for person in (adult, child)]
    totals = [('avia', 1000, 700, [participants[0]]), ('rail', 500, 300, participants), ('hotel', 800, 600, participants)]
    created = []
    for kind, price, cost, people in totals:
        response = admin_client.post(f'/api/v1/orders/{order.pk}/services/', {'kind': kind, 'title': f'Услуга {kind}', 'supplier': str(supplier.pk), 'currency': 'RUB', 'supplier_cost': str(cost), 'client_total': str(price), 'participants': [str(p.pk) for p in people]}, format='json')
        assert response.status_code == 201, response.content
        service = response.json()
        assert {row['participant'] for row in service['passengers']} == {str(p.pk) for p in people}
        booked = admin_client.post(f"/api/v1/services/{service['id']}/manual-book/", {'version': service['version'], 'supplier_reference': f'BOOK-{kind}'}, format='json')
        assert booked.status_code == 200, booked.content
        response = admin_client.post(f"/api/v1/services/{service['id']}/manual-issue/", {'version': booked.json()['version'], 'document_number': f'TICKET-{kind}'}, format='json')
        assert response.status_code == 200, response.content
        created.append(response.json())
    assert FinancialObligation.objects.filter(order=order).count() == 6
    assert sum(row.original_amount for row in FinancialObligation.objects.filter(order=order, direction='client_receivable')) == 2300
    request = {'kind': 'invoice', 'counterparty_type': 'company', 'counterparty_id': str(company.pk), 'currency': 'RUB'}
    invoice = admin_client.post('/api/v1/accounting/documents/', request, format='json')
    assert invoice.status_code == 201, invoice.content
    assert invoice.json()['total'] == '2300.00'
    # A stale/repeated issue cannot duplicate the two accruals.
    duplicate = admin_client.post(f"/api/v1/services/{created[0]['id']}/manual-issue/", {'version': created[0]['version'], 'document_number': 'REPEAT'}, format='json')
    assert duplicate.status_code == 409
    assert FinancialObligation.objects.filter(order=order).count() == 6
    blocked = admin_client.patch(f"/api/v1/services/{created[0]['id']}/", {'version': created[0]['version'], 'client_total': '1200'}, format='json')
    assert blocked.status_code == 409
    assert blocked.json()['error']['code'] == 'ACCOUNTING_CORRECTION_REQUIRED'


def test_operator_service_document_and_money_access(operator_client, operator_user, admin_user, tenant):
    person = Person.objects.create(tenant=tenant, surname='Тест', given_name='Пассажир')
    own = Order.objects.create(tenant=tenant, number='OWN-ACCESS', client_person=person, operator=operator_user)
    hidden = Order.objects.create(tenant=tenant, number='HIDDEN-ACCESS', client_person=person, operator=admin_user)
    for order in (own, hidden):
        OrderService.objects.create(tenant=tenant, order=order, title=order.number, kind='hotel', client_total=100, supplier_cost=70, markup=20, agency_fee=10)
        Document.objects.create(tenant=tenant, order=order, title=order.number, kind='other')
    confidential = Document.objects.create(tenant=tenant, order=own, title='Паспорт', kind='passport', is_confidential=True)
    rows = operator_client.get('/api/v1/services/').json()['results']
    assert [row['title'] for row in rows] == ['OWN-ACCESS']
    assert 'supplier_cost' not in rows[0] and 'markup' not in rows[0]
    overview = operator_client.get(f'/api/v1/orders/{own.pk}/overview/').json()
    assert 'supplier_cost' not in overview['services'][0]
    assert overview['finance_summary'] == {}
    assert str(confidential.pk) not in {row['id'] for row in overview['documents']}
    assert [row['title'] for row in operator_client.get('/api/v1/documents/').json()['results']] == ['OWN-ACCESS']


def test_coexecutors_can_complete_task_without_order_access(admin_client, tenant, admin_user, operator_user, operator_client):
    person = Person.objects.create(tenant=tenant, surname='Тест', given_name='Клиент')
    order = Order.objects.create(tenant=tenant, number='COLLAB', client_person=person, operator=admin_user)
    response = admin_client.post('/api/v1/tasks/', {'order': str(order.pk), 'title': 'Совместная задача', 'assignee': str(admin_user.pk), 'coexecutors': [str(operator_user.pk)]}, format='json')
    assert response.status_code == 201, response.content
    task = response.json()
    assert operator_client.get('/api/v1/tasks/?mine=true').json()['results'][0]['id'] == task['id']
    assert operator_client.get(f'/api/v1/orders/{order.pk}/').status_code == 404
    url = f"/api/v1/orders/{order.pk}/tasks/{task['id']}/"
    assert operator_client.patch(url, {'status': 'in_progress', 'version': 0}, format='json').status_code == 409
    changed = operator_client.patch(url, {'status': 'completed', 'version': 1}, format='json')
    assert changed.status_code == 200, changed.content
    assert changed.json()['completed_at']
    assert operator_client.delete(url).status_code == 204
    assert OrderTask.objects.get(pk=task['id']).archived_at


def test_batch_services_are_atomic_idempotent_and_keep_subgroups(admin_client, tenant, admin_user):
    person = Person.objects.create(tenant=tenant, surname='Группа', given_name='Тест')
    order = Order.objects.create(tenant=tenant, number='BATCH', client_person=person, operator=admin_user)
    first = OrderParticipant.objects.create(tenant=tenant, order=order, person=person)
    second = OrderParticipant.objects.create(tenant=tenant, order=order, guest_snapshot={'name': 'Второй пассажир'})
    payload = {'version': 1, 'services': [
        {'kind': 'rail', 'title': 'Группа ЖД', 'currency': 'RUB', 'client_total': '300', 'participants': [str(first.pk), str(second.pk)], 'allocations': [{'participant': str(first.pk), 'price': '100', 'seat_ref': '10'}, {'participant': str(second.pk), 'price': '200', 'seat_ref': '12'}]},
        {'kind': 'hotel', 'title': 'Отель подгруппы', 'currency': 'USD', 'client_total': '80', 'participants': [str(first.pk)]},
    ]}
    url = f'/api/v1/orders/{order.pk}/services/batch/'
    broken = {'version': 1, 'services': [payload['services'][0], {'kind': 'invalid', 'title': 'Ошибка'}]}
    assert admin_client.post(url, broken, format='json').status_code == 400
    assert not OrderService.objects.filter(order=order).exists()
    result = admin_client.post(url, payload, format='json', HTTP_IDEMPOTENCY_KEY='batch-001')
    assert result.status_code == 201, result.content
    assert result.json()['order_version'] == 2
    assert len(result.json()['services']) == 2
    assert admin_client.post(url, payload, format='json', HTTP_IDEMPOTENCY_KEY='batch-001').status_code == 201
    assert OrderService.objects.filter(order=order).count() == 2
    assert {p.seat_ref for p in ServicePassenger.objects.filter(service__kind='rail')} == {'10', '12'}


def test_operator_cannot_read_customer_financial_metrics(operator_client, operator_user, tenant):
    from crm.models import ClientProfile
    person = Person.objects.create(tenant=tenant, surname='Финансы', given_name='Тест')
    ClientProfile.objects.create(tenant=tenant, person=person)
    company = Company.objects.create(tenant=tenant, legal_name='Компания с финансами')
    order = Order.objects.create(tenant=tenant, number='MONEY', client_company=company, operator=operator_user)
    OrderService.objects.create(tenant=tenant, order=order, title='Скрытая экономика', kind='rail', supplier_cost=70, client_total=100, status='issued')
    company_data = operator_client.get('/api/v1/companies/').json()['results'][0]
    assert company_data['metrics']['financial_access'] is False
    assert 'spent' not in company_data['metrics'] and 'debt' not in company_data['metrics']
    personal = operator_client.get('/api/v1/me/statistics/').json()
    assert personal['profit'] == {}
