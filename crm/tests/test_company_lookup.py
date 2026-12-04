import io
import json
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from common.errors import ApiError
from crm.company_lookup import registry_company
from crm.models import Company

pytestmark = pytest.mark.django_db
URL = '/api/v1/companies/lookup/'


@override_settings(DADATA_API_TOKEN='')
def test_existing_company_is_returned_without_registry_or_creation(admin_client, tenant):
    company = Company.objects.create(tenant=tenant, legal_name='ООО Тест', tax_id='7707083893')
    with patch('crm.company_lookup.registry_company') as registry:
        response = admin_client.post(URL, {'tax_id': company.tax_id}, format='json')
    assert response.status_code == 200
    assert response.json()['source'] == 'crm'
    assert response.json()['company']['id'] == str(company.id)
    assert Company.objects.count() == 1
    registry.assert_not_called()


@override_settings(DADATA_API_TOKEN='')
def test_does_not_expose_other_tenant_or_archived_company(admin_client, other_tenant):
    Company.objects.create(tenant=other_tenant, legal_name='Private', tax_id='7707083893')
    response = admin_client.post(URL, {'tax_id': '7707083893'}, format='json')
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'REGISTRY_NOT_CONFIGURED'
    assert 'Private' not in response.content.decode()


@pytest.mark.parametrize('tax_id', ['', '12345', 'a7707083893', '1' * 33, None])
def test_invalid_inn_never_calls_registry(admin_client, tax_id):
    with patch('crm.company_lookup.registry_company') as registry:
        response = admin_client.post(URL, {'tax_id': tax_id}, format='json')
    assert response.status_code == 400
    registry.assert_not_called()


def test_requires_authentication():
    assert APIClient().post(URL, {'tax_id': '7707083893'}, format='json').status_code == 401


def test_external_result_does_not_create_company(admin_client):
    fields = {'legal_name': 'ООО Реестр', 'tax_id': '7707083893'}
    with patch('crm.company_lookup.registry_company', return_value=fields):
        response = admin_client.post(URL, {'tax_id': fields['tax_id']}, format='json')
    assert response.status_code == 200
    assert response.json() == {'source': 'registry', 'company': fields}
    assert not Company.objects.exists()


@override_settings(DADATA_API_TOKEN='test-token-not-live')
def test_registry_normalization_and_no_secret_in_response():
    payload = {'suggestions': [{'data': {'inn': '7707083893', 'name': {'full_with_opf': 'ООО Тест', 'short_with_opf': 'Тест'}, 'okpo': '12345', 'management': {'name': 'Иванов'}, 'address': {'unrestricted_value': 'Москва'}}}]}
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = io.BytesIO(json.dumps(payload).encode())
    with patch('crm.company_lookup.build_opener', return_value=opener):
        result = registry_company('7707083893')
    assert result == {'legal_name': 'ООО Тест', 'short_name': 'Тест', 'tax_id': '7707083893', 'okpo': '12345', 'kpp':'', 'ogrn':'', 'legal_address': 'Москва', 'director': 'Иванов'}
    request = opener.open.call_args.args[0]
    assert request.full_url == 'https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party'
    assert opener.open.call_args.kwargs['timeout'] == 8
    assert 'test-token' not in str(result)


@override_settings(DADATA_API_TOKEN='test-token-not-live')
@pytest.mark.parametrize('payload', [{'suggestions': []}, {'suggestions': [{'data': {'inn': 'other'}}]}])
def test_registry_requires_exact_inn(payload):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = io.BytesIO(json.dumps(payload).encode())
    with patch('crm.company_lookup.build_opener', return_value=opener), pytest.raises(ApiError) as error:
        registry_company('7707083893')
    assert error.value.code == 'COMPANY_NOT_FOUND'


@override_settings(DADATA_API_TOKEN='test-token-not-live')
def test_registry_timeout_is_recoverable_and_sanitized():
    opener = MagicMock()
    opener.open.side_effect = URLError('private transport details')
    with patch('crm.company_lookup.build_opener', return_value=opener), pytest.raises(ApiError) as error:
        registry_company('7707083893')
    assert error.value.code == 'REGISTRY_UNAVAILABLE'
    assert 'private' not in error.value.message
