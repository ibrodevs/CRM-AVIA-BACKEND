import hashlib
import hmac

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from rest_framework import serializers
from rest_framework import status as http
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.audit import audit
from common.errors import ApiError
from common.models import AuditEvent
from common.outbox import emit_event
from common.pagination import DefaultPagination
from common.transports import is_configured, not_configured_reason
from communications.models import (
    ChatThread,
    Message,
    OutboundMessageDelivery,
    ThreadParticipant,
    WebhookEvent,
)


class ThreadSerializer(serializers.ModelSerializer):
    assignee_name = serializers.SerializerMethodField()

    def get_assignee_name(self, obj):
        return (obj.assignee.get_full_name() or obj.assignee.email) if obj.assignee_id else ""

    def validate(self, attrs):
        request = self.context.get("request")
        if not request:
            return attrs
        from orders.selectors import orders_visible_to
        visible = orders_visible_to(request.user).filter(archived_at__isnull=True)
        order, service = attrs.get("order"), attrs.get("service")
        if order and not visible.filter(pk=order.pk).exists():
            raise serializers.ValidationError({"order": "Заказ недоступен"})
        if service and (service.tenant_id != request.user.tenant_id or not visible.filter(pk=service.order_id).exists() or (order and service.order_id != order.pk)):
            raise serializers.ValidationError({"service": "Услуга недоступна или не принадлежит заказу"})
        if service and not order:
            attrs['order'] = service.order
        return attrs

    unread_count = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    order_number = serializers.CharField(source="order.number", read_only=True, default="")
    pinned = serializers.SerializerMethodField()
    is_archived = serializers.SerializerMethodField()

    class Meta:
        model = ChatThread
        fields = [
            "id",
            "type",
            "order",
            "order_number",
            "assignee",
            "assignee_name",
            "service",
            "title",
            "external_channel",
            "status",
            "unread_count",
            "last_message",
            "pinned",
            "is_archived",
            "created_at",
        ]
        read_only_fields = ["id", "created_at", "assignee", "assignee_name"]

    def get_unread_count(self, obj) -> int:
        if "thread_summaries" in self.context:
            return self.context["thread_summaries"][obj.pk]["unread_count"]
        request = self.context.get("request")
        if request is None:
            return 0
        participant = obj.participants.filter(user=request.user, left_at__isnull=True).first()
        if participant is None:
            return 0
        qs = obj.messages.filter(deleted_at__isnull=True)
        if participant.last_read_message_id:
            qs = qs.filter(id__gt=participant.last_read_message_id)
        return qs.exclude(author_user=request.user).count()

    def get_last_message(self, obj) -> dict[str, str] | None:
        if "thread_summaries" in self.context:
            message = self.context["thread_summaries"][obj.pk]["last_message"]
        else:
            message = obj.messages.filter(deleted_at__isnull=True).order_by("-created_at").first()
        if message is None:
            return None
        return {
            "id": str(message.id),
            "type": message.type,
            "body": message.body[:200],
            "created_at": message.created_at,
        }

    def get_pinned(self, obj) -> bool:
        if "thread_summaries" in self.context:
            return self.context["thread_summaries"][obj.pk]["pinned"]
        request = self.context.get("request")
        if request is None:
            return False
        return obj.participants.filter(
            user=request.user, left_at__isnull=True, is_pinned=True
        ).exists()

    def get_is_archived(self, obj) -> bool:
        if "thread_summaries" in self.context:
            return self.context["thread_summaries"][obj.pk]["is_archived"]
        request = self.context.get("request")
        return bool(request and obj.participants.filter(user=request.user, left_at__isnull=True, is_archived=True).exists())


def thread_summaries(threads, user):
    """Load only a page of memberships, latest messages and unread counts."""
    result = {row.pk: {"unread_count": 0, "last_message": None, "pinned": False, "is_archived": False} for row in threads}
    if not result:
        return result
    unread = Q(pk__in=[])
    for participant in ThreadParticipant.objects.filter(thread_id__in=result, user=user, left_at__isnull=True):
        row = result[participant.thread_id]
        row.update(pinned=participant.is_pinned, is_archived=participant.is_archived)
        condition = Q(thread_id=participant.thread_id)
        if participant.last_read_message_id:
            condition &= Q(id__gt=participant.last_read_message_id)
        unread |= condition
    messages = Message.objects.filter(thread_id__in=result, deleted_at__isnull=True)
    for row in messages.filter(unread).exclude(author_user=user).values("thread_id").annotate(total=Count("id")):
        result[row["thread_id"]]["unread_count"] = row["total"]
    latest = messages.annotate(_position=Window(
        expression=RowNumber(), partition_by=[F("thread_id")], order_by=F("created_at").desc(),
    )).filter(_position=1)
    for message in latest:
        result[message.thread_id]["last_message"] = message
    return result


class MessageSerializer(serializers.ModelSerializer):
    author_name = serializers.CharField(source="author_user.get_full_name", read_only=True, default="")
    attachment_document = serializers.UUIDField(source="attachment.document_id", read_only=True)
    attachment_name = serializers.CharField(source="attachment.original_name", read_only=True)
    attachment_size = serializers.IntegerField(source="attachment.size_bytes", read_only=True)

    class Meta:
        model = Message
        fields = [
            "id",
            "type",
            "body",
            "is_internal",
            "author_user",
            "author_name",
            "author_external",
            "reply_to",
            "attachment",
            "attachment_document",
            "attachment_name",
            "attachment_size",
            "service_card",
            "delivery_state",
            "edited_at",
            "deleted_at",
            "created_at",
        ]


def _threads_qs(request):
    qs = ChatThread.objects.filter(tenant_id=request.user.tenant_id, archived_at__isnull=True)
    allowed_types = []
    if has_permission(request.user, "communications.view_internal"):
        allowed_types += ["internal", "supplier"]
    if has_permission(request.user, "communications.view_client"):
        allowed_types.append("client")
    from orders.selectors import orders_visible_to
    visible = orders_visible_to(request.user).filter(archived_at__isnull=True)
    return qs.filter(type__in=allowed_types).filter(Q(order__isnull=True) | Q(order__in=visible) | Q(participants__user=request.user, participants__left_at__isnull=True)).distinct()


def _get_thread(request, thread_id) -> ChatThread:
    thread = _threads_qs(request).filter(pk=thread_id).first()
    if thread is None:
        raise ApiError(code="NOT_FOUND", message="Тред не найден", status_code=404)
    return thread


class ThreadListCreateView(GenericAPIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]
    pagination_class = DefaultPagination
    serializer_class = ThreadSerializer

    def get(self, request):
        qs = _threads_qs(request).select_related("order")
        params = request.query_params
        archived = params.get("archived", "all")
        if archived in ("true", "false"):
            membership = ThreadParticipant.objects.filter(thread_id=OuterRef("pk"), user=request.user, left_at__isnull=True, is_archived=True)
            qs = qs.annotate(personally_archived=Exists(membership)).filter(personally_archived=archived == "true")
        if thread_type := params.get("type"):
            qs = qs.filter(type=thread_type)
        if order_id := params.get("order"):
            qs = qs.filter(order_id=order_id)
        if q := params.get("q", "").strip():
            qs = qs.filter(Q(title__icontains=q))
        page = self.paginate_queryset(qs.order_by("-updated_at"))
        return self.get_paginated_response(
            ThreadSerializer(page, many=True, context={"request": request, "thread_summaries": thread_summaries(page, request.user)}).data
        )

    def post(self, request):
        payload = request.data.copy()
        person_id, supplier_id = payload.pop("client_person", None), payload.pop("supplier", None)
        entity = None
        person = None
        if person_id:
            from crm.models import Person
            person = Person.objects.filter(pk=person_id, tenant_id=request.user.tenant_id, archived_at__isnull=True).first()
            if person is None:
                raise ApiError(code="NOT_FOUND", message="Клиент не найден", status_code=404)
            entity = f"person:{person.id}"
            payload["type"] = "client"
            payload["external_channel"] = ""
        elif supplier_id:
            from suppliers.models import Supplier
            supplier = Supplier.objects.filter(pk=supplier_id, tenant_id=request.user.tenant_id, archived_at__isnull=True).first()
            if supplier is None:
                raise ApiError(code="NOT_FOUND", message="Поставщик не найден", status_code=404)
            entity = f"supplier:{supplier.id}"
            payload["type"] = "supplier"
            payload["external_channel"] = ""
        serializer = ThreadSerializer(data=payload, context={"request": request})
        serializer.is_valid(raise_exception=True)
        thread_type = serializer.validated_data.get("type")
        needed = "communications.view_client" if thread_type == "client" else "communications.view_internal"
        if not has_permission(request.user, needed):
            raise ApiError(code="PERMISSION_DENIED", message=f"Нет права {needed}", status_code=403)
        if entity:
            existing = ChatThread.objects.filter(tenant_id=request.user.tenant_id, type=thread_type, external_account=entity, archived_at__isnull=True, participants__user=request.user, participants__left_at__isnull=True).first()
            if existing:
                return Response(ThreadSerializer(existing, context={"request": request}).data)
        with transaction.atomic():
            thread = serializer.save(tenant_id=request.user.tenant_id, created_by=request.user, assignee=request.user, external_account=entity or "")
            ThreadParticipant.objects.create(
                tenant_id=request.user.tenant_id,
                thread=thread,
                user=request.user,
                role="owner",
                created_by=request.user,
            )
            if person:
                ThreadParticipant.objects.create(tenant_id=request.user.tenant_id, thread=thread, person=person, role="member", created_by=request.user)
        return Response(
            ThreadSerializer(thread, context={"request": request}).data, status=http.HTTP_201_CREATED
        )


class ThreadMessagesView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def get(self, request, thread_id):
        """Cursor-пагинация ?before=<message_id> для чатов с миллионами сообщений."""
        thread = _get_thread(request, thread_id)
        qs = thread.messages.select_related("author_user").order_by("-id")
        if before := request.query_params.get("before"):
            before_message = thread.messages.filter(pk=before).first()
            if before_message:
                qs = qs.filter(id__lt=before_message.id)
        limit = min(int(request.query_params.get("limit", 50)), 200)
        messages = list(qs[:limit])
        return Response(
            {
                "results": MessageSerializer(reversed(messages), many=True).data,
                "has_more": len(messages) == limit,
            }
        )


class ThreadSendView(APIView):
    permission_classes = [require("communications.send")]

    def post(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        body = str(request.data.get("body", "")).strip()
        message_type = str(request.data.get("type", "text"))
        internal_note = serializers.BooleanField().run_validation(request.data.get("internal_note", False))
        attachment = None
        if attachment_id := request.data.get("attachment"):
            from documents.models import DocumentVersion
            from documents.selectors import documents_visible_to
            attachment = DocumentVersion.objects.filter(
                pk=attachment_id, document__in=documents_visible_to(request.user)
            ).first() if has_permission(request.user, "documents.view") else None
            if attachment is None:
                raise ApiError(code="VALIDATION_ERROR", message="Вложение не найдено", status_code=400)
        if reply_id := request.data.get("reply_to"):
            if not thread.messages.filter(pk=reply_id).exists():
                raise serializers.ValidationError({"reply_to": "Сообщение относится к другому диалогу"})
        if card_id := request.data.get("service_card"):
            from offers.models import ServiceCard
            if not ServiceCard.objects.filter(pk=card_id, tenant_id=request.user.tenant_id).filter(Q(order=thread.order) | Q(order__isnull=True)).exists():
                raise serializers.ValidationError({"service_card": "Карточка недоступна"})
        message_type = serializers.ChoiceField(choices=Message.Kind.values).run_validation(message_type)
        if not body and message_type == "text" and attachment is None:
            raise ApiError(code="VALIDATION_ERROR", message="body обязателен", status_code=400)
        with transaction.atomic():
            message = Message.objects.create(
                tenant_id=thread.tenant_id,
                thread=thread,
                author_user=request.user,
                type=message_type,
                body=body,
                is_internal=internal_note,
                attachment=attachment,
                reply_to_id=request.data.get("reply_to"),
                service_card_id=request.data.get("service_card"),
                created_by=request.user,
            )

            delivery = None
            if thread.type == "client" and thread.external_channel and not internal_note:
                delivery = OutboundMessageDelivery.objects.create(
                    message=message,
                    channel=thread.external_channel,
                    recipient=thread.external_account,
                )
                # Пока очередь не разобрана, сообщение не считается доставленным:
                # состояние «отправлено» проставит воркер после реальной отправки.
                message.delivery_state = Message.DeliveryState.QUEUED
                message.save(update_fields=["delivery_state"])
            thread.updated_by = request.user
            thread.save(update_fields=["updated_at", "updated_by"])
            emit_event(
                "chat.message.created",
                message,
                payload={"thread_id": str(thread.id), "thread_type": thread.type},
            )

            for mention in _extract_mentions(body):
                emit_event("chat.mention", message, payload={"thread_id": str(thread.id), "mention": mention})
        payload = MessageSerializer(message).data
        if delivery is not None:
            configured = is_configured(thread.external_channel)
            payload["delivery"] = {
                "channel": thread.external_channel,
                "recipient": delivery.recipient,
                "state": delivery.state,
                "channel_configured": configured,
                "detail": "Поставлено в очередь отправки"
                if configured
                else not_configured_reason(thread.external_channel),
            }
        return Response(payload, status=http.HTTP_201_CREATED)


class ThreadPinView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def post(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        participant, _ = ThreadParticipant.objects.get_or_create(
            thread=thread,
            user=request.user,
            left_at__isnull=True,
            defaults={"tenant_id": thread.tenant_id, "created_by": request.user},
        )
        participant.is_pinned = bool(request.data.get("pinned", True))
        participant.updated_by = request.user
        participant.save(update_fields=["is_pinned", "updated_by", "updated_at"])
        audit(
            "communications.thread_pinned" if participant.is_pinned else "communications.thread_unpinned",
            actor=request.user,
            resource=thread,
            request=request,
        )
        return Response({"pinned": participant.is_pinned})


class ThreadArchiveView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def post(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        data = serializers.Serializer(data=request.data)
        data.fields["archived"] = serializers.BooleanField()
        data.is_valid(raise_exception=True)
        participant, _ = ThreadParticipant.objects.get_or_create(
            thread=thread, user=request.user, left_at__isnull=True,
            defaults={"tenant_id": thread.tenant_id, "created_by": request.user},
        )
        participant.is_archived = data.validated_data["archived"]
        participant.updated_by = request.user
        participant.save(update_fields=["is_archived", "updated_by", "updated_at"])
        audit("communications.thread_archived" if participant.is_archived else "communications.thread_unarchived", actor=request.user, resource=thread, request=request)
        return Response({"is_archived": participant.is_archived})


class ThreadHistoryView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def get(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        audit_events = AuditEvent.objects.filter(
            tenant_id=request.user.tenant_id,
            resource_type="ChatThread",
            resource_id=str(thread.id),
        ).order_by("-occurred_at")[:100]
        system_messages = thread.messages.filter(type=Message.Kind.SYSTEM).order_by("-created_at")[:100]
        rows = [
            {
                "type": "audit",
                "action": event.action,
                "actor": str(event.actor_id) if event.actor_id else None,
                "reason": event.reason,
                "occurred_at": event.occurred_at,
            }
            for event in audit_events
        ] + [
            {
                "type": "system_message",
                "action": message.body,
                "actor": str(message.author_user_id) if message.author_user_id else None,
                "reason": "",
                "occurred_at": message.created_at,
            }
            for message in system_messages
        ]
        rows.sort(key=lambda row: row["occurred_at"], reverse=True)
        return Response({"thread": str(thread.id), "results": rows[:100]})


def _extract_mentions(body: str) -> list[str]:
    import re

    return re.findall(r"@([\w.@+-]+)", body)


class ThreadReadView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def post(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        message_id = request.data.get("message")
        message = (
            thread.messages.filter(pk=message_id).first()
            if message_id
            else thread.messages.order_by("-id").first()
        )
        participant, _ = ThreadParticipant.objects.get_or_create(
            thread=thread,
            user=request.user,
            left_at__isnull=True,
            defaults={"tenant_id": thread.tenant_id, "created_by": request.user},
        )
        participant.last_read_message = message
        participant.last_read_at = timezone.now()
        participant.save(update_fields=["last_read_message", "last_read_at"])
        emit_event(
            "chat.message.read", thread, payload={"user_id": str(request.user.id)}, audience_user=request.user
        )
        return Response({"last_read_message": str(message.id) if message else None})


class ThreadParticipantsView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def get(self, request, thread_id):
        thread = _get_thread(request, thread_id)
        return Response(
            [
                {
                    "id": str(p.id),
                    "user": str(p.user_id) if p.user_id else None,
                    "person": str(p.person_id) if p.person_id else None,
                    "external_identity": p.external_identity,
                    "role": p.role,
                    "joined_at": p.joined_at,
                    "left_at": p.left_at,
                }
                for p in thread.participants.all()
            ]
        )

    def post(self, request, thread_id):
        from accounts.models import User

        thread = _get_thread(request, thread_id)
        user = User.objects.filter(pk=request.data.get("user"), tenant_id=request.user.tenant_id).first()
        if user is None:
            raise ApiError(code="VALIDATION_ERROR", message="Пользователь не найден", status_code=400)
        participant, created = ThreadParticipant.objects.get_or_create(
            thread=thread,
            user=user,
            left_at__isnull=True,
            defaults={"tenant_id": thread.tenant_id, "created_by": request.user},
        )
        return Response(
            {"id": str(participant.id)}, status=http.HTTP_201_CREATED if created else http.HTTP_200_OK
        )


class UnreadCountView(APIView):
    permission_classes = [require("communications.view_internal", "communications.view_client")]

    def get(self, request):
        total = 0
        threads = _threads_qs(request).filter(
            participants__user=request.user, participants__left_at__isnull=True
        )
        for thread in threads:
            participant = thread.participants.filter(user=request.user).first()
            qs = thread.messages.filter(deleted_at__isnull=True).exclude(author_user=request.user)
            if participant and participant.last_read_message_id:
                qs = qs.filter(id__gt=participant.last_read_message_id)
            total += qs.count()
        return Response({"unread": total})


class IncomingWebhookView(APIView):
    """Входящие webhook внешних каналов: подпись, replay, дедупликация (ТЗ §17)."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    def post(self, request, provider):
        secret = getattr(settings, "WEBHOOK_SECRETS", {}).get(provider, "")
        signature = request.headers.get("X-Webhook-Signature", "")
        payload_bytes = request.body or b"{}"
        signature_valid = False
        if secret:
            expected = hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()
            signature_valid = hmac.compare_digest(expected, signature)
            if not signature_valid:
                raise ApiError(code="INVALID_SIGNATURE", message="Подпись не совпадает", status_code=401)
        external_event_id = str(request.data.get("event_id", ""))
        if not external_event_id:
            raise ApiError(code="VALIDATION_ERROR", message="event_id обязателен", status_code=400)
        stored_payload = request.data
        if provider == 'telegram' and str((request.data.get('message') or {}).get('text', '')).startswith('/start') and 'psc_' in str((request.data.get('message') or {}).get('text', '')):
            stored_payload = {**request.data, 'message': {**(request.data.get('message') or {}), 'text': '[account binding]'}}
        event, created = WebhookEvent.objects.get_or_create(
            provider=provider,
            external_event_id=external_event_id,
            defaults={"payload": stored_payload, "signature_valid": signature_valid},
        )
        if not created:
            return Response({"status": "duplicate"})

        message_data = request.data.get("message") or {}
        if provider == 'telegram' and signature_valid:
            from accounts.messenger_bindings import complete_telegram_binding
            if complete_telegram_binding(message_data.get('text', ''), request.data.get('sender', '')):
                return Response({'status': 'binding_confirmed'})
        thread = ChatThread.objects.filter(
            external_channel=provider,
            external_account=str(request.data.get("account", "")),
        ).first()
        if thread is not None and message_data.get("text"):
            message = Message.objects.create(
                tenant_id=thread.tenant_id,
                thread=thread,
                author_external=str(request.data.get("sender", "")),
                type="text",
                body=str(message_data["text"]),
                external_message_id=str(message_data.get("id", "")),
                delivery_state="delivered",
            )
            emit_event(
                "chat.message.created",
                message,
                payload={"thread_id": str(thread.id), "thread_type": thread.type},
                tenant_id=thread.tenant_id,
            )
        event.processed_at = timezone.now()
        event.save(update_fields=["processed_at"])
        return Response({"status": "ok"})


class ThreadTransferView(APIView):
    permission_classes = [require('communications.send')]

    @transaction.atomic
    def post(self, request, thread_id):
        from accounts.models import User
        thread = _get_thread(request, thread_id)
        thread = ChatThread.objects.select_for_update().get(pk=thread.pk)
        if thread.assignee_id not in (None, request.user.pk) and not has_permission(request.user, 'orders.reassign') and not has_permission(request.user, 'communications.moderate'):
            raise ApiError(code='PERMISSION_DENIED', message='Передать диалог может ответственный или руководитель', status_code=403)
        user_id = serializers.UUIDField().run_validation(request.data.get('assignee'))
        reason = serializers.CharField(max_length=4000).run_validation(request.data.get('reason', ''))
        recipient = User.objects.filter(pk=user_id, tenant_id=request.user.tenant_id, status='active', archived_at__isnull=True).first()
        code = 'communications.view_client' if thread.type == 'client' else 'communications.view_internal'
        if recipient is None or not has_permission(recipient, code) or not has_permission(recipient, 'communications.send'):
            raise serializers.ValidationError({'assignee': 'Сотрудник недоступен для этого диалога'})
        previous = thread.assignee_id
        thread.assignee = recipient
        thread.version += 1
        thread.updated_by = request.user
        thread.save(update_fields=['assignee', 'version', 'updated_by', 'updated_at'])
        ThreadParticipant.objects.get_or_create(thread=thread, user=recipient, left_at__isnull=True, defaults={'tenant_id': thread.tenant_id, 'created_by': request.user})
        Message.objects.create(tenant_id=thread.tenant_id, thread=thread, author_user=request.user, type='system', body=f'Диалог передан: {recipient.get_full_name() or recipient.email}. {reason}', is_internal=True, created_by=request.user)
        audit('chat.transferred', actor=request.user, resource=thread, request=request, reason=reason, before={'assignee': str(previous) if previous else None}, after={'assignee': str(recipient.pk)})
        emit_event('chat.transferred', thread, audience_user=recipient, payload={'reason': reason})
        return Response(ThreadSerializer(thread, context={'request': request}).data)
