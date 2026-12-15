from datetime import timedelta
from io import BytesIO

import pytest
from django.utils import timezone
from openpyxl import load_workbook
from pypdf import PdfReader

from conftest import auth_client
from crm.models import Company, SettlementProfile
from finance.models import AccountingDocument, AccountingLine, FinancialObligation
from orders.models import Order
from services.models import OrderService
from suppliers.models import Supplier

pytestmark = pytest.mark.django_db


@pytest.fixture
def data(tenant, admin_user, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    company = Company.objects.create(tenant=tenant, legal_name='Тестовая компания', tax_id='1234567890')
    SettlementProfile.objects.create(tenant=tenant, company=company, mode='credit', credit_days=14)
    order = Order.objects.create(tenant=tenant, client_company=company, operator=admin_user, number='ACC-1')
    supplier = Supplier.objects.create(tenant=tenant, name='Поставщик')
    service = OrderService.objects.create(tenant=tenant, order=order, supplier=supplier, title='Москва — Казань', kind='rail', status='issued', client_total='1200', agency_fee='200', currency='RUB')
    obligation = FinancialObligation.objects.create(tenant=tenant, order=order, service=service, direction='client_receivable', currency='RUB', original_amount='1200', paid_amount='400', status='partial')
    return company, order, service, obligation, supplier


def payload(data, **extra):
    company = data[0]
    return {'kind': 'invoice', 'counterparty_type': 'company', 'counterparty_id': str(company.pk), 'currency': 'RUB', **extra}


def test_server_invoice_pdf_history_and_duplicate_protection(admin_client, data):
    preview = admin_client.post('/api/v1/accounting/preview/', payload(data), format='json')
    assert preview.status_code == 200, preview.content
    body = preview.json()
    assert body['total'] == '1200.00'
    assert body['lines'][0]['service_amount'] == '1000.00'
    assert body['lines'][0]['service_fee'] == '200.00'
    assert body['due_date'] == (timezone.localdate() + timedelta(days=14)).isoformat()
    response = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json')
    assert response.status_code == 201, response.content
    record = response.json()
    repeated = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json')
    assert repeated.status_code == 200
    assert repeated.json()['id'] == record['id']
    assert AccountingLine.objects.count() == 1
    file = admin_client.get(f"/api/v1/accounting/documents/{record['id']}/file/")
    assert file.status_code == 200
    assert file['Content-Type'] == 'application/pdf'
    pdf = PdfReader(BytesIO(file.content))
    assert abs(float(pdf.pages[0].mediabox.width) - 595.28) < 1
    text = ''.join(page.extract_text() for page in pdf.pages)
    assert 'Казань' in text and '1200.00' in text and record['number'] in text
    # Stored file and XLSX stay reproducible after live data changes.
    data[3].paid_amount = 500
    data[3].save()
    conflict = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json')
    assert conflict.status_code == 409
    assert conflict.json()['error']['code'] == 'ACCOUNTING_ALREADY_INCLUDED'
    assert admin_client.get(f"/api/v1/accounting/documents/{record['id']}/file/").content == file.content
    book_file = admin_client.get(f"/api/v1/accounting/documents/{record['id']}/file/?export=xlsx")
    sheet = load_workbook(BytesIO(book_file.content)).active
    assert sheet['E2'].value == 1200 and sheet['F2'].value == 400
    assert admin_client.get('/api/v1/accounting/documents/').json()['count'] == 1


def test_void_preserves_old_file_and_releases_lines(admin_client, data):
    record = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json').json()
    url = f"/api/v1/accounting/documents/{record['id']}/void/"
    assert admin_client.post(url, {'version': 1}, format='json').status_code == 400
    assert admin_client.post(url, {'version': 0, 'reason': 'Ошибка'}, format='json').status_code == 409
    response = admin_client.post(url, {'version': 1, 'reason': 'Исправление состава'}, format='json')
    assert response.status_code == 200, response.content
    assert not AccountingLine.objects.get().active
    new = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json')
    assert new.status_code == 201
    assert new.json()['number'] != record['number']
    assert AccountingDocument.objects.count() == 2


def test_profiles_validate_templates_and_versions(admin_client, data):
    url = f'/api/v1/accounting/profiles/company/{data[0].pk}/'
    assert admin_client.get(url).json()['payment_days'] == 14
    body = {'payment_days': 30, 'period': 'monthly', 'separate_fee': False, 'description_template': '{order} · {passengers} · {reference}', 'version': 0}
    saved = admin_client.put(url, body, format='json')
    assert saved.status_code == 200, saved.content
    assert saved.json()['version'] == 1
    assert admin_client.put(url, body, format='json').status_code == 409
    body['version'] = 1
    body['description_template'] = '{service.__class__}'
    assert admin_client.put(url, body, format='json').status_code == 400
    body['description_template'] = '{service:1000000}'
    assert admin_client.put(url, body, format='json').status_code == 400


def test_supplier_reconciliation_and_counterparty_validation(admin_client, data, tenant):
    FinancialObligation.objects.create(tenant=tenant, order=data[1], service=data[2], direction='supplier_payable', original_amount=900, paid_amount=300, currency='RUB')
    response = admin_client.post('/api/v1/accounting/documents/', payload(data, kind='reconciliation', counterparty_type='supplier', counterparty_id=str(data[4].pk)), format='json')
    assert response.status_code == 201, response.content
    assert response.json()['total'] == '900.00'
    invalid = admin_client.post('/api/v1/accounting/documents/', payload(data, counterparty_type='supplier', counterparty_id=str(data[4].pk)), format='json')
    assert invalid.status_code == 400
    other = Company.objects.create(tenant=tenant, legal_name='Иная компания')
    invalid = admin_client.post('/api/v1/accounting/documents/', payload(data, counterparty_id=str(other.pk), obligations=[str(data[3].pk)]), format='json')
    assert invalid.status_code == 400


def test_accounting_is_finance_only_and_cross_tenant_files_are_hidden(admin_client, operator_client, data, other_tenant, accountant_user):
    body = payload(data)
    assert operator_client.post('/api/v1/accounting/documents/', body, format='json').status_code == 403
    assert operator_client.get('/api/v1/accounting/documents/').status_code == 403
    record = admin_client.post('/api/v1/accounting/documents/', body, format='json').json()
    assert operator_client.get(f"/api/v1/accounting/documents/{record['id']}/file/").status_code == 403
    from conftest import make_user
    foreign = auth_client(make_user(other_tenant, 'accounting-foreign@test.local', 'admin'))
    assert foreign.get(f"/api/v1/accounting/documents/{record['id']}/file/").status_code == 404


def test_preview_change_requires_a_new_review(admin_client, data):
    body = payload(data)
    preview = admin_client.post('/api/v1/accounting/preview/', body, format='json').json()
    data[3].original_amount = 1300
    data[3].save()
    issued = admin_client.post('/api/v1/accounting/documents/', {**body, 'preview_fingerprint': preview['fingerprint']}, format='json')
    assert issued.status_code == 409
    assert issued.json()['error']['code'] == 'ACCOUNTING_PREVIEW_CHANGED'
    assert AccountingDocument.objects.count() == 0


def test_issuer_details_are_versioned_and_included_in_pdf(admin_client, data):
    url = '/api/v1/accounting/issuer/'
    initial = admin_client.get(url).json()
    initial.update({'legal_name': 'Исполнитель ПСЦ', 'tax_id': '9876543210', 'bank_account': '40702810000000000001', 'bank_name': 'Тестовый банк'})
    response = admin_client.put(url, initial, format='json')
    assert response.status_code == 200, response.content
    assert response.json()['version'] == 1
    assert admin_client.put(url, initial, format='json').status_code == 409
    record = admin_client.post('/api/v1/accounting/documents/', payload(data), format='json').json()
    file = admin_client.get(f"/api/v1/accounting/documents/{record['id']}/file/")
    text = ''.join(page.extract_text() for page in PdfReader(BytesIO(file.content)).pages)
    assert 'Исполнитель ПСЦ' in text and '40702810000000000001' in text
