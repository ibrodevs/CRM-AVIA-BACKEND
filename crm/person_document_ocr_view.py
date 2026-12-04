"""Эндпоинт распознавания документа личности.

Ничего не сохраняет: возвращает поля для подстановки в карточку физлица,
чтобы OCR был именно альтернативой ручному вводу анкеты.
"""

from __future__ import annotations

import hashlib

from django.db.models import Q
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.errors import ApiError
from crm.models import Person, PersonDocument
from crm.person_document_ocr import recognize_person_document
from crm.serializers import PersonSerializer
from documents.services import validate_upload


class PersonDocumentRecognizeView(APIView):
    permission_classes = [require("crm.change")]

    def post(self, request):
        file = request.FILES.get("file")
        if file is None:
            raise ApiError(code="VALIDATION_ERROR", message="Файл документа не передан", status_code=400)
        validate_upload(file)
        content = file.read()
        result = recognize_person_document(content, mime=file.content_type or "")
        fields = result.get("fields") or {}
        matches = Q()
        if fields.get("surname") and fields.get("given_name") and fields.get("birth_date"):
            matches |= ((Q(surname__iexact=fields["surname"], given_name__iexact=fields["given_name"])
                         | Q(latin_surname__iexact=fields["surname"], latin_given_name__iexact=fields["given_name"]))
                        & Q(birth_date=fields["birth_date"]))
        if fields.get("number") and has_permission(request.user, "crm.view_person_documents"):
            digest = hashlib.sha256(str(fields["number"]).replace(" ", "").upper().encode()).hexdigest()
            matches |= Q(pk__in=PersonDocument.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True, number_hash=digest).values("person_id"))
        candidates = Person.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True).filter(matches).prefetch_related("documents", "loyalty_cards")[:10] if matches else []
        result["candidates"] = PersonSerializer(candidates, many=True).data
        result["file_name"] = file.name
        return Response(result)
