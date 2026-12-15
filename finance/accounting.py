"""Internal accounting documents built from locked server-side obligations."""
import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from string import Formatter
from xml.sax.saxutils import escape

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.audit import audit
from common.errors import ApiError
from common.locking import check_version
from common.pagination import DefaultPagination
from finance.models import (
    AccountingCounter,
    AccountingDocument,
    AccountingLine,
    AccountingProfile,
    FinancialObligation,
)
from orders.selectors import orders_visible_to

TITLES = {'invoice': 'Счёт', 'act': 'Акт оказанных услуг', 'register': 'Реестр услуг', 'reconciliation': 'Акт сверки'}
TOKENS = {'service', 'route', 'passengers', 'reference', 'order', 'dates'}


def counterparty(user, kind, ident):
    from crm.models import Company, Person
    from suppliers.models import Supplier
    models = {'company': Company, 'person': Person, 'supplier': Supplier}
    model = models.get(kind)
    obj = model.objects.filter(pk=ident, tenant_id=user.tenant_id, archived_at__isnull=True).first() if model else None
    if obj is None:
        raise ApiError(code='NOT_FOUND', message='Контрагент не найден', status_code=404)
    return obj


def profile_data(user, kind, ident):
    obj = counterparty(user, kind, ident)
    profile = AccountingProfile.objects.filter(tenant_id=user.tenant_id, counterparty_type=kind, counterparty_id=ident).first()
    days = getattr(getattr(obj, 'settlement', None), 'credit_days', 0) if kind == 'company' else 0
    return {
        'counterparty_type': kind, 'counterparty_id': str(ident), 'payment_days': profile.payment_days if profile else days,
        'period': profile.period if profile else 'monthly', 'separate_fee': profile.separate_fee if profile else True,
        'description_template': profile.description_template if profile else '{service} · {route} · {passengers} · {reference}',
        'version': profile.version if profile else 0,
    }


class ProfileInput(serializers.Serializer):
    payment_days = serializers.IntegerField(min_value=0, max_value=3650)
    period = serializers.ChoiceField(choices=['manual', 'weekly', 'monthly'])
    separate_fee = serializers.BooleanField()
    description_template = serializers.CharField(max_length=1000)
    version = serializers.IntegerField()

    def validate_description_template(self, value):
        try:
            for _, name, spec, conv in Formatter().parse(value):
                if name is not None and (name not in TOKENS or spec or conv):
                    raise ValueError()
        except ValueError:
            raise serializers.ValidationError('Допустимы только поля: ' + ', '.join(sorted(TOKENS))) from None
        return value


class AccountingProfileView(APIView):
    permission_classes = [require('finance.view')]

    def get(self, request, kind, counterparty_id):
        return Response(profile_data(request.user, kind, counterparty_id))

    @transaction.atomic
    def put(self, request, kind, counterparty_id):
        if not has_permission(request.user, 'finance.reconcile'):
            raise ApiError(code='PERMISSION_DENIED', message='Нет права изменения бухгалтерских правил', status_code=403)
        obj = counterparty(request.user, kind, counterparty_id)
        # Serialize first profile creation too, rather than relying on a unique error.
        type(obj).objects.select_for_update().get(pk=obj.pk)
        serializer = ProfileInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        profile = AccountingProfile.objects.select_for_update().filter(tenant_id=request.user.tenant_id, counterparty_type=kind, counterparty_id=counterparty_id).first()
        version = data.pop('version')
        if profile:
            check_version(profile, version)
            for field, value in data.items():
                setattr(profile, field, value)
            profile.version += 1
            profile.updated_by = request.user
            profile.save()
        else:
            if version != 0:
                raise ApiError(code='VERSION_CONFLICT', message='Обновите правила контрагента', status_code=409)
            profile = AccountingProfile.objects.create(tenant_id=request.user.tenant_id, counterparty_type=kind, counterparty_id=counterparty_id, created_by=request.user, **data)
        audit('accounting.profile_updated', actor=request.user, resource=profile, request=request, after=data)
        return Response(profile_data(request.user, kind, counterparty_id))


class BuildInput(serializers.Serializer):
    kind = serializers.ChoiceField(choices=list(TITLES))
    counterparty_type = serializers.ChoiceField(choices=['company', 'person', 'supplier'])
    counterparty_id = serializers.UUIDField()
    currency = serializers.RegexField(r'^[A-Z]{3}$')
    issue_date = serializers.DateField(required=False)
    preview_fingerprint = serializers.RegexField(r'^[0-9a-f]{64}$', required=False)
    period_from = serializers.DateField(required=False, allow_null=True)
    period_to = serializers.DateField(required=False, allow_null=True)
    obligations = serializers.ListField(child=serializers.UUIDField(), required=False, allow_empty=False, max_length=500)

    def validate(self, data):
        if bool(data.get('period_from')) != bool(data.get('period_to')):
            raise serializers.ValidationError('Укажите обе границы отчётного периода')
        if data.get('period_from') and data['period_to'] < data['period_from']:
            raise serializers.ValidationError('Неверный отчётный период')
        if 'obligations' in data and len(set(data['obligations'])) != len(data['obligations']):
            raise serializers.ValidationError('Обязательства повторяются')
        if data['counterparty_type'] == 'supplier' and data['kind'] in {'invoice', 'act'}:
            raise serializers.ValidationError('Для поставщика доступны реестр и акт сверки')
        return data


def eligible_obligations(user, data):
    qs = FinancialObligation.objects.filter(
        tenant_id=user.tenant_id, archived_at__isnull=True, currency=data['currency'],
        order__in=orders_visible_to(user).filter(archived_at__isnull=True),
    ).exclude(status='cancelled')
    kind, ident = data['counterparty_type'], data['counterparty_id']
    if kind == 'supplier':
        qs = qs.filter(service__supplier_id=ident, direction__in=['supplier_payable', 'supplier_refund'])
    else:
        qs = qs.filter(**{f'order__client_{kind}_id': ident}, direction__in=['client_receivable', 'client_refund'])
    if data.get('period_from'):
        qs = qs.filter(created_at__date__gte=data['period_from'], created_at__date__lte=data['period_to'])
    if 'obligations' in data:
        qs = qs.filter(pk__in=data['obligations'])
    return qs


def line_snapshot(obligation, profile):
    service, order = obligation.service, obligation.order
    passengers = ', '.join(p.person.full_name if p.person_id else (p.guest_snapshot or {}).get('name', '') for p in order.participants.filter(status='active').select_related('person'))
    if service:
        assigned = list(service.passengers.filter(status='active').select_related('participant__person'))
        if assigned:
            passengers = ', '.join(p.participant.person.full_name if p.participant.person_id else (p.participant.guest_snapshot or {}).get('name', '') for p in assigned)
    from services.travel_presentation import service_booking_reference
    tokens = {
        'service': service.title if service else 'Начисление по заказу', 'order': order.number,
        'route': service.title if service else order.purpose,
        'passengers': passengers, 'reference': service_booking_reference(service) if service else '',
        'dates': ' — '.join(d.isoformat() for d in (service.starts_at, service.ends_at) if d) if service else '',
    }
    sign = -1 if obligation.direction.endswith('_refund') else 1
    amount = obligation.original_amount * sign
    fee = (service.agency_fee or Decimal('0')) * sign if service and not obligation.aftersale_case_id else Decimal('0')
    # Fees cannot exceed or invert an obligation's value; special adjustments stay separate.
    if abs(fee) > abs(amount):
        fee = Decimal('0')
    return {
        'obligation': str(obligation.pk), 'service': str(service.pk) if service else None,
        'order': str(order.pk), 'order_number': order.number, 'description': profile['description_template'].format(**tokens).strip(' ·'),
        'date': timezone.localdate(obligation.created_at).isoformat(), 'reference': tokens['reference'], 'passengers': passengers,
        'amount': str(amount), 'service_amount': str(amount - fee), 'service_fee': str(fee),
        'paid': str(obligation.paid_amount * sign), 'outstanding': str(obligation.outstanding_amount * sign),
        'due_date': obligation.due_date.isoformat() if obligation.due_date else None,
    }


def build_snapshot(user, data, rows):
    obj = counterparty(user, data['counterparty_type'], data['counterparty_id'])
    profile = profile_data(user, data['counterparty_type'], data['counterparty_id'])
    lines = [line_snapshot(row, profile) for row in rows]
    issue_date = data.get('issue_date') or timezone.localdate()
    return {
        'kind': data['kind'], 'counterparty_type': data['counterparty_type'], 'counterparty_id': str(obj.pk),
        'counterparty_name': str(obj), 'tax_id': getattr(obj, 'tax_id', ''), 'legal_address': getattr(obj, 'legal_address', ''),
        'issuer_name': user.tenant.name, 'issuer': (user.tenant.settings or {}).get('accounting_issuer', {}), 'currency': data['currency'], 'issue_date': issue_date.isoformat(),
        'period_from': data['period_from'].isoformat() if data.get('period_from') else None,
        'period_to': data['period_to'].isoformat() if data.get('period_to') else None,
        'due_date': (issue_date + timedelta(days=profile['payment_days'])).isoformat(), 'profile': profile,
        'lines': lines, 'total': str(sum((Decimal(row['amount']) for row in lines), Decimal('0'))),
        'paid': str(sum((Decimal(row['paid']) for row in lines), Decimal('0'))),
        'outstanding': str(sum((Decimal(row['outstanding']) for row in lines), Decimal('0'))),
    }


def render_pdf(snapshot, number):
    font_path = Path(__file__).resolve().parent.parent / 'documents' / 'fonts'
    if 'AccountingSans' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont('AccountingSans', str(font_path / 'NotoSans-Regular.ttf')))
    style = ParagraphStyle('accounting', fontName='AccountingSans', fontSize=9, leading=13)
    heading = ParagraphStyle('heading', parent=style, fontSize=15, leading=20, spaceAfter=12)
    def para(value):
        return Paragraph(escape(str(value)).replace('\n', '<br/>'), style)
    story = [Paragraph(escape(f"{TITLES[snapshot['kind']]} № {number}"), heading)]
    for text in [f"Дата: {snapshot['issue_date']}", f"Исполнитель: {snapshot['issuer_name']}", f"Контрагент: {snapshot['counterparty_name']}", f"ИНН: {snapshot['tax_id']}", f"Период: {snapshot['period_from'] or 'все операции'} — {snapshot['period_to'] or ''}", f"Валюта: {snapshot['currency']}", f"Срок оплаты: {snapshot['due_date']}"]:
        story.append(para(text))
    issuer = snapshot.get('issuer', {})
    for title, field in [('Полное наименование исполнителя', 'legal_name'), ('ИНН исполнителя', 'tax_id'), ('КПП / код регистрации', 'registration_code'), ('Адрес исполнителя', 'address'), ('Банк', 'bank_name'), ('Расчётный счёт', 'bank_account'), ('БИК / код банка', 'bank_code'), ('Корреспондентский счёт', 'correspondent_account'), ('Подписант', 'signatory')]:
        if issuer.get(field):
            story.append(para(f"{title}: {issuer[field]}"))
    if snapshot.get('legal_address'):
        story.append(para(f"Адрес контрагента: {snapshot['legal_address']}"))
    story.append(Spacer(1, 14))
    separate = snapshot['profile']['separate_fee']
    header = ['№', 'Заказ / описание услуги', 'Услуга', 'Сбор', 'Итого'] if separate else ['№', 'Заказ / описание услуги', 'Итого']
    data = [[para(cell) for cell in header]]
    for index, line in enumerate(snapshot['lines'], 1):
        row = [index, f"{line['order_number']}\n{line['description']}"]
        row += [line['service_amount'], line['service_fee'], line['amount']] if separate else [line['amount']]
        data.append([para(value) for value in row])
    widths = [24, 245, 77, 65, 80] if separate else [24, 407, 80]
    table = Table(data, colWidths=widths, repeatRows=1, hAlign='LEFT', splitInRow=1)
    table.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#edf2f8')), ('GRID', (0, 0), (-1, -1), .4, colors.HexColor('#ccd5df')), ('TOPPADDING', (0, 0), (-1, -1), 7), ('BOTTOMPADDING', (0, 0), (-1, -1), 7)]))
    story += [table, Spacer(1, 15), para(f"Итого: {snapshot['total']} {snapshot['currency']}")]
    if snapshot['kind'] == 'reconciliation':
        story += [para(f"Оплачено: {snapshot['paid']}"), para(f"Сальдо: {snapshot['outstanding']}")]
    story += [Spacer(1, 30), para('Исполнитель ____________________     Заказчик ____________________')]
    buffer = BytesIO()
    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=42, rightMargin=42, topMargin=42, bottomMargin=42).build(story)
    return buffer.getvalue()


def record_data(record):
    return {key: str(getattr(record, key)) if key in {'id', 'counterparty_id', 'total', 'file_document_id'} else getattr(record, key) for key in ['id', 'number', 'kind', 'counterparty_type', 'counterparty_id', 'issue_date', 'period_from', 'period_to', 'due_date', 'currency', 'total', 'status', 'version', 'file_document_id']} | {'counterparty_name': record.snapshot['counterparty_name']}


@transaction.atomic
def issue_document(request, data):
    user = request.user
    obj = counterparty(user, data['counterparty_type'], data['counterparty_id'])
    type(obj).objects.select_for_update().get(pk=obj.pk)
    rows = list(eligible_obligations(user, data).select_for_update(of=('self',)).select_related('order', 'service').order_by('id')[:501])
    if len(rows) > 500:
        raise serializers.ValidationError('Сузьте период: не более 500 операций в документе')
    if not rows or ('obligations' in data and len(rows) != len(data['obligations'])):
        raise serializers.ValidationError('Нет доступных операций для выбранного контрагента, периода и валюты')
    snapshot = build_snapshot(user, data, rows)
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if data.get('preview_fingerprint') and data['preview_fingerprint'] != fingerprint:
        raise ApiError(code='ACCOUNTING_PREVIEW_CHANGED', message='Операции или правила изменились. Проверьте расчёт ещё раз.', status_code=409)
    existing = AccountingDocument.objects.filter(tenant_id=user.tenant_id, fingerprint=fingerprint, status='issued').first()
    if existing:
        return existing, False
    if data['kind'] in {'invoice', 'act'}:
        if AccountingLine.objects.filter(obligation__in=rows, kind=data['kind'], active=True).exists():
            raise ApiError(code='ACCOUNTING_ALREADY_INCLUDED', message='Часть операций уже включена в документ этого вида. Откройте историю или аннулируйте предыдущий документ с причиной.', status_code=409)
    year = int(snapshot['issue_date'][:4])
    counter, _ = AccountingCounter.objects.get_or_create(tenant_id=user.tenant_id, year=year)
    counter = AccountingCounter.objects.select_for_update().get(pk=counter.pk)
    counter.value += 1
    counter.save(update_fields=['value'])
    number = f"{data['kind'].upper()}-{year}-{counter.value:06d}"
    from documents.models import Document
    from documents.services import add_document_version
    file_document = Document.objects.create(tenant_id=user.tenant_id, kind='invoice' if data['kind'] == 'invoice' else 'act' if data['kind'] == 'act' else 'other', title=f'{TITLES[data["kind"]]} № {number}', source='generated', company_id=obj.pk if data['counterparty_type'] == 'company' else None, person_id=obj.pk if data['counterparty_type'] == 'person' else None, document_date=snapshot['issue_date'], document_number=number, amount=snapshot['total'], currency=data['currency'], is_confidential=True, metadata={'accounting': True, 'counterparty_type': data['counterparty_type'], 'counterparty_id': str(obj.pk)}, created_by=user)
    record = AccountingDocument.objects.create(tenant_id=user.tenant_id, kind=data['kind'], number=number, counterparty_type=data['counterparty_type'], counterparty_id=obj.pk, issue_date=snapshot['issue_date'], period_from=snapshot['period_from'], period_to=snapshot['period_to'], due_date=snapshot['due_date'], currency=data['currency'], total=snapshot['total'], snapshot=snapshot, fingerprint=fingerprint, file_document=file_document, created_by=user)
    if data['kind'] in {'invoice', 'act'}:
        AccountingLine.objects.bulk_create([AccountingLine(document=record, obligation=row, kind=data['kind']) for row in rows])
    add_document_version(file_document, content=render_pdf(snapshot, number), mime='application/pdf', name=f'{number}.pdf', user=user, origin='generated')
    audit('accounting.document_issued', actor=user, resource=record, request=request, after={'number': number, 'kind': data['kind'], 'obligations': [str(row.pk) for row in rows]})
    return record, True


class AccountingDocumentsView(GenericAPIView):
    permission_classes = [require('finance.view')]
    pagination_class = DefaultPagination

    def get(self, request):
        qs = AccountingDocument.objects.filter(tenant_id=request.user.tenant_id).order_by('-created_at', 'id')
        for field in ('counterparty_type', 'counterparty_id', 'kind', 'status'):
            if value := request.query_params.get(field):
                if field == 'counterparty_id':
                    value = serializers.UUIDField().run_validation(value)
                qs = qs.filter(**{field: value})
        page = self.paginate_queryset(qs)
        return self.get_paginated_response([record_data(record) for record in page])

    def post(self, request):
        if not has_permission(request.user, 'documents.generate'):
            raise ApiError(code='PERMISSION_DENIED', message='Нет права формирования документов', status_code=403)
        serializer = BuildInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        record, created = issue_document(request, serializer.validated_data)
        return Response(record_data(record), status=201 if created else 200)


class AccountingPreviewView(APIView):
    permission_classes = [require('finance.view')]

    def post(self, request):
        serializer = BuildInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        rows = list(eligible_obligations(request.user, data).select_related('order', 'service').order_by('id')[:501])
        if len(rows) > 500:
            raise serializers.ValidationError('Сузьте период: не более 500 операций в документе')
        snapshot = build_snapshot(request.user, data, rows)
        fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return Response({**snapshot, 'fingerprint': fingerprint})


class AccountingFileView(APIView):
    permission_classes = [require('finance.view')]

    def get(self, request, record_id):
        record = AccountingDocument.objects.filter(tenant_id=request.user.tenant_id, pk=record_id).first()
        if record is None:
            raise ApiError(code='NOT_FOUND', message='Документ не найден', status_code=404)
        export = request.query_params.get('export', 'pdf')
        if export not in {'pdf', 'xlsx'}:
            raise serializers.ValidationError('Допустимы pdf или xlsx')
        if export == 'xlsx':
            if not has_permission(request.user, 'finance.export'):
                raise ApiError(code='PERMISSION_DENIED', message='Нет права экспорта', status_code=403)
            book = Workbook()
            sheet = book.active
            sheet.title = 'Операции'
            sheet.append(['Заказ', 'Описание', 'Услуга', 'Сбор', 'Итого', 'Оплачено', 'Сальдо', 'Валюта'])
            for row in record.snapshot['lines']:
                # Escape user strings to prevent spreadsheet formula injection.
                def text(value):
                    return "'" + value if value.startswith(('=', '+', '-', '@')) else value
                sheet.append([text(row['order_number']), text(row['description']), *[Decimal(row[k]) for k in ('service_amount', 'service_fee', 'amount', 'paid', 'outstanding')], record.currency])
            buffer = BytesIO()
            book.save(buffer)
            content = buffer.getvalue()
            mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        else:
            version = record.file_document.versions.order_by('-version').first()
            with version.file.open('rb') as handle:
                content = handle.read()
            mime = 'application/pdf'
        audit('accounting.document_downloaded', actor=request.user, resource=record, request=request, after={'format': export})
        response = HttpResponse(content, content_type=mime)
        response['Content-Disposition'] = f'attachment; filename="{record.number}.{export}"'
        response['Cache-Control'] = 'private, no-store'
        return response


class AccountingVoidView(APIView):
    permission_classes = [require('finance.reconcile')]

    @transaction.atomic
    def post(self, request, record_id):
        record = AccountingDocument.objects.select_for_update().filter(tenant_id=request.user.tenant_id, pk=record_id).first()
        if record is None:
            raise ApiError(code='NOT_FOUND', message='Документ не найден', status_code=404)
        check_version(record, request.data.get('version'))
        reason = serializers.CharField(max_length=4000).run_validation(request.data.get('reason', ''))
        if record.status != 'issued':
            raise ApiError(code='ACCOUNTING_DOCUMENT_VOID', message='Документ уже аннулирован', status_code=409)
        record.status, record.void_reason = 'void', reason
        record.version += 1
        record.updated_by = request.user
        record.save()
        record.lines.update(active=False)
        record.file_document.status = 'void'
        record.file_document.save(update_fields=['status'])
        audit('accounting.document_voided', actor=request.user, resource=record, request=request, reason=reason)
        return Response(record_data(record))


class IssuerInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    legal_name = serializers.CharField(max_length=255)
    tax_id = serializers.CharField(max_length=32, allow_blank=True)
    registration_code = serializers.CharField(max_length=32, allow_blank=True, required=False, default='')
    address = serializers.CharField(max_length=1000, allow_blank=True)
    bank_name = serializers.CharField(max_length=255, allow_blank=True)
    bank_account = serializers.CharField(max_length=100, allow_blank=True)
    bank_code = serializers.CharField(max_length=64, allow_blank=True)
    correspondent_account = serializers.CharField(max_length=100, allow_blank=True)
    signatory = serializers.CharField(max_length=255, allow_blank=True)


class AccountingIssuerView(APIView):
    permission_classes = [require('finance.view')]

    def get(self, request):
        data = (request.user.tenant.settings or {}).get('accounting_issuer', {})
        return Response({'legal_name': request.user.tenant.name, **{field: '' for field in IssuerInput().fields if field not in {'legal_name', 'version'}}, **data, 'version': (request.user.tenant.settings or {}).get('accounting_issuer_version', 0)})

    @transaction.atomic
    def put(self, request):
        if not has_permission(request.user, 'settings.manage'):
            raise ApiError(code='PERMISSION_DENIED', message='Реквизиты организации изменяет администратор', status_code=403)
        serializer = IssuerInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        from tenancy.models import Organization
        organization = Organization.objects.select_for_update().get(pk=request.user.tenant_id)
        data = dict(serializer.validated_data)
        expected = data.pop('version')
        current_version = (organization.settings or {}).get('accounting_issuer_version', 0)
        if expected != current_version:
            raise ApiError(code='VERSION_CONFLICT', message='Реквизиты изменены другим пользователем. Обновите форму.', status_code=409)
        organization.settings = {**(organization.settings or {}), 'accounting_issuer': data, 'accounting_issuer_version': current_version + 1}
        organization.save(update_fields=['settings', 'updated_at'])
        audit('accounting.issuer_updated', actor=request.user, resource=organization, request=request, after={'fields': sorted(serializer.validated_data)})
        return Response({**data, 'version': current_version + 1})
