from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import require
from common.audit import audit
from common.errors import ApiError
from common.locking import check_version
from common.outbox import emit_event
from crm.models import ClientProfile, Person
from crm.serializers import PersonSerializer


class PersonMergeView(APIView):
    permission_classes = [require("crm.change")]

    def post(self, request, person_id):
        target_id = serializers.UUIDField().run_validation(request.data.get("target"))
        if target_id == person_id:
            raise serializers.ValidationError({"target": "Выберите другую карточку"})
        try:
            with transaction.atomic():
                people = {person.pk: person for person in Person.objects.select_for_update().filter(
                    tenant_id=request.user.tenant_id, pk__in=[person_id, target_id], archived_at__isnull=True,
                ).order_by("pk")}
                if len(people) != 2:
                    raise ApiError(code="NOT_FOUND", message="Карточка не найдена", status_code=404)
                source, target = people[person_id], people[target_id]
                check_version(source, request.data.get("version"))
                check_version(target, request.data.get("target_version"))
                # Keep primary values; fill missing fields only. The archived
                # source retains every original value for subsequent inspection.
                for field in Person._meta.fields:
                    if field.name in {"surname", "given_name", "middle_name", "latin_surname", "latin_given_name", "latin_middle_name", "birth_date", "gender", "citizenship", "phone", "secondary_phone", "email", "city", "preferred_language", "preferred_channel"}:
                        if not getattr(target, field.name) and getattr(source, field.name):
                            setattr(target, field.name, getattr(source, field.name))
                if source.notes and source.notes != target.notes:
                    target.notes = "\n\n".join(value for value in (target.notes, source.notes) if value)
                transferred = {}
                for relation in Person._meta.get_fields(include_hidden=True):
                    if not relation.auto_created or not (relation.one_to_many or relation.one_to_one):
                        continue
                    model, field = relation.related_model, relation.field
                    qs = model._base_manager.filter(**{field.attname: source.pk})
                    if any(item.name == "tenant" for item in model._meta.fields):
                        qs = qs.filter(tenant_id=request.user.tenant_id)
                    if model is ClientProfile and ClientProfile.objects.filter(person=target).exists():
                        qs.update(archived_at=timezone.now(), status="inactive")
                        continue
                    count = qs.update(**{field.attname: target.pk})
                    if count:
                        transferred[f"{model._meta.label}.{field.name}"] = count
                target.version += 1
                target.updated_by = request.user
                target.save()
                source.archived_at = timezone.now()
                source.status = "merged"
                source.version += 1
                source.updated_by = request.user
                source.save()
                audit("crm.person_merged", actor=request.user, resource=target, request=request,
                      reason="Объединение дубликатов", after={"source": str(source.pk), "target": str(target.pk), "transferred": transferred})
                emit_event("crm.person.updated", target, payload={"action": "merged", "source": str(source.pk)})
        except IntegrityError as exc:
            # Roll back every transfer: memberships and active participants may
            # have unique constraints, and must never be silently discarded.
            raise ApiError(code="MERGE_CONFLICT", message="У карточек есть совпадающие связи с компанией или заказом. Устраните повторяющиеся связи перед объединением; изменения не сохранены.", status_code=409) from exc
        return Response({"person": PersonSerializer(target).data, "source": str(source.pk), "transferred": transferred})
