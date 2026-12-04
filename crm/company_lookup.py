"""Tenant-safe company lookup; external registry access is optional and server-only."""

import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import require
from common.errors import ApiError
from crm.models import Company
from crm.serializers import CompanySerializer


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def registry_company(tax_id):
    token = getattr(settings, "DADATA_API_TOKEN", "")
    if not token:
        raise ApiError(
            code="REGISTRY_NOT_CONFIGURED",
            message="В CRM компания не найдена. Внешний реестр не подключён: заполните реквизиты вручную.",
            status_code=503,
        )
    if len(tax_id) not in (10, 12):
        raise ApiError(
            code="REGISTRY_COUNTRY_UNSUPPORTED",
            message="Внешний реестр поддерживает ИНН РФ из 10 или 12 цифр. Заполните реквизиты вручную.",
        )
    request = Request(
        "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party",
        data=json.dumps({"query": tax_id, "branch_type": "MAIN", "count": 5}).encode(),
        headers={"Authorization": f"Token {token}", "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=8) as response:
            payload = json.loads(response.read(1_000_000))
        suggestions = payload["suggestions"]
        matches = [item["data"] for item in suggestions if item.get("data", {}).get("inn") == tax_id]
        if not matches:
            raise ApiError(code="COMPANY_NOT_FOUND", message="Компания с таким ИНН не найдена в реестре.", status_code=404)
        data = matches[0]
        name = data.get("name") or {}
        return {
            "legal_name": name.get("full_with_opf") or name.get("full") or "",
            "short_name": name.get("short_with_opf") or name.get("short") or "",
            "tax_id": tax_id,
            "okpo": data.get("okpo") or "",
            "kpp": data.get("kpp") or "",
            "ogrn": data.get("ogrn") or "",
            "legal_address": (data.get("address") or {}).get("unrestricted_value") or (data.get("address") or {}).get("value") or "",
            "director": (data.get("management") or {}).get("name") or "",
        }
    except (HTTPError, URLError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ApiError(
            code="REGISTRY_UNAVAILABLE",
            message="Реестр временно недоступен. Повторите поиск или заполните реквизиты вручную.",
            status_code=503,
        ) from error


class CompanyLookupView(APIView):
    permission_classes = [require("crm.view"), require("crm.change")]

    def post(self, request):
        tax_id = str(request.data.get("tax_id") or "").strip()
        if not re.fullmatch(r"[0-9]{6,32}", tax_id):
            raise ApiError(code="INVALID_TAX_ID", message="Введите ИНН: от 6 до 32 цифр.", fields={"tax_id": ["Некорректный ИНН"]})
        existing = Company.objects.filter(
            tenant_id=request.user.tenant_id, archived_at__isnull=True, tax_id=tax_id
        ).first()
        if existing:
            return Response({"source": "crm", "company": CompanySerializer(existing).data})
        return Response({"source": "registry", "company": registry_company(tax_id)})
