"""Edit live CRM records, never booking snapshots; all IDs remain tenant/person scoped."""

import hashlib

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.audit import audit
from common.errors import ApiError
from crm.models import LoyaltyCard, PersonDocument
from crm.serializers import LoyaltyCardSerializer, PersonDocumentSerializer


class PersonDocumentDetailView(APIView):
    permission_classes = [require("crm.change")]

    @transaction.atomic
    def patch(self, request, person_id, document_id):
        document = (
            PersonDocument.objects.select_for_update()
            .filter(
                pk=document_id,
                person_id=person_id,
                person__archived_at__isnull=True,
                tenant_id=request.user.tenant_id,
                archived_at__isnull=True,
            )
            .first()
        )
        if not document:
            raise ApiError(code="NOT_FOUND", message="Документ недоступен", status_code=404)
        # Masked numbers must never be posted back as replacement plaintext.
        if set(request.data) - {"status"} and not has_permission(request.user, "crm.view_person_documents"):
            raise ApiError(
                code="PERMISSION_DENIED", message="Нет права редактировать личный документ", status_code=403
            )
        if request.data.get("status", document.status) not in {"active", "archived"}:
            raise ApiError(code="VALIDATION_ERROR", message="Некорректный статус документа", status_code=400)
        serializer = PersonDocumentSerializer(
            document, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        from orders.models import OrderParticipant
        from services.models import ServicePassenger

        identity_fields = {
            "number",
            "type",
            "series",
            "issued_at",
            "expires_at",
            "issuing_country",
            "nationality",
        }
        identity_changed = any(key in data and data[key] != getattr(document, key) for key in identity_fields)
        if identity_changed and (
            OrderParticipant.objects.filter(
                tenant_id=request.user.tenant_id, booking_document=document
            ).exists()
            or ServicePassenger.objects.filter(tenant_id=request.user.tenant_id, document=document).exists()
        ):
            raise ApiError(
                code="DOCUMENT_IN_USE",
                message="Документ уже использован в заказе. Добавьте новый документ вместо изменения исторических данных; старый можно перенести в архив.",
                status_code=409,
            )
        number = data.get("number", document.number)
        number_hash = hashlib.sha256(str(number).replace(" ", "").upper().encode()).hexdigest()
        duplicate = (
            PersonDocument.objects.filter(
                tenant_id=request.user.tenant_id,
                archived_at__isnull=True,
                type=data.get("type", document.type),
                issuing_country=data.get("issuing_country", document.issuing_country),
                number_hash=number_hash,
            )
            .exclude(pk=document.pk)
            .exists()
        )
        if duplicate and data.get("status") != "archived":
            raise ApiError(
                code="DUPLICATE_DOCUMENT",
                message="Документ с таким номером уже зарегистрирован",
                status_code=409,
            )
        try:
            with transaction.atomic():
                serializer.save(
                    updated_by=request.user,
                    version=document.version + 1,
                    archived_at=timezone.now() if data.get("status") == "archived" else None,
                )
        except IntegrityError as error:
            raise ApiError(
                code="DUPLICATE_DOCUMENT", message="Документ уже зарегистрирован", status_code=409
            ) from error
        audit(
            "crm.person_document_updated",
            actor=request.user,
            resource=document.person,
            request=request,
            after={"document_id": str(document.pk), "status": document.status},
        )
        return Response(serializer.data)


class PersonLoyaltyCardDetailView(APIView):
    permission_classes = [require("crm.change")]

    @transaction.atomic
    def patch(self, request, person_id, card_id):
        card = (
            LoyaltyCard.objects.select_for_update()
            .filter(
                pk=card_id,
                person_id=person_id,
                person__archived_at__isnull=True,
                tenant_id=request.user.tenant_id,
                archived_at__isnull=True,
            )
            .first()
        )
        if not card:
            raise ApiError(code="NOT_FOUND", message="Бонусная карта недоступна", status_code=404)
        if request.data.get("status", card.status) not in {"active", "archived", "inactive"}:
            raise ApiError(code="VALIDATION_ERROR", message="Некорректный статус карты", status_code=400)
        serializer = LoyaltyCardSerializer(card, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                serializer.save(
                    updated_by=request.user,
                    version=card.version + 1,
                    archived_at=timezone.now() if request.data.get("status") == "archived" else None,
                )
        except IntegrityError as error:
            raise ApiError(
                code="DUPLICATE_LOYALTY_CARD", message="Бонусная карта уже зарегистрирована", status_code=409
            ) from error
        audit(
            "crm.person_loyalty_updated",
            actor=request.user,
            resource=card.person,
            request=request,
            after={"card_id": str(card.pk), "status": card.status},
        )
        return Response(serializer.data)
