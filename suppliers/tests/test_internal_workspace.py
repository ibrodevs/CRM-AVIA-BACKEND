import pytest

from crm.models import Person
from documents.models import Document
from finance.models import FinancialObligation
from orders.models import Order
from services.models import OrderService
from suppliers.models import Supplier

pytestmark = pytest.mark.django_db


def test_supplier_workspace_uses_real_payables_and_respects_access(admin_client, operator_client, tenant, admin_user, operator_user):
    supplier = Supplier.objects.create(tenant=tenant, name='Поставщик учёта')
    person = Person.objects.create(tenant=tenant, surname='Тест', given_name='Клиент')
    for i, user in enumerate((admin_user, operator_user)):
        order = Order.objects.create(tenant=tenant, number=f'SUP-{i}', client_person=person, operator=user)
        service = OrderService.objects.create(tenant=tenant, order=order, supplier=supplier, kind='hotel', title=f'Услуга {i}', supplier_cost=900, client_total=1200, currency='RUB')
        FinancialObligation.objects.create(tenant=tenant, order=order, service=service, direction='supplier_payable', currency='RUB', original_amount=900, paid_amount=100, status='partial')
    doc = Document.objects.create(tenant=tenant, supplier=supplier, title='Договор поставщика', kind='contract')
    url = f'/api/v1/suppliers/{supplier.pk}/workspace/'
    admin = admin_client.get(url).json()
    assert admin['services_count'] == 2
    assert admin['finance']['RUB']['debt'] == '1600.00'
    assert admin['documents'][0]['id'] == str(doc.pk)
    operator = operator_client.get(url).json()
    assert operator['services_count'] == 1
    assert operator['finance'] is None
    assert 'supplier_cost' not in operator['services'][0]
    assert operator_client.get('/api/v1/documents/', {'supplier': str(supplier.pk)}).json()['count'] == 1
