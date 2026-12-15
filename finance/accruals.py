"""Idempotent accruals for internal/manual issuance; no money is transferred."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from common.errors import ApiError
from finance.models import AccountingLine, AccountingProfile, FinancialObligation


def payment_days(service, *, supplier=False):
    order = service.order
    kind = 'supplier' if supplier else 'company' if order.client_company_id else 'person'
    ident = service.supplier_id if supplier else order.client_company_id or order.client_person_id
    profile = AccountingProfile.objects.filter(tenant_id=service.tenant_id, counterparty_type=kind, counterparty_id=ident).first() if ident else None
    if profile:
        return profile.payment_days
    if not supplier and order.client_company_id:
        return getattr(getattr(order.client_company, 'settlement', None), 'credit_days', 0)
    return 0


@transaction.atomic
def sync_service_obligations(service, user):
    if service.status != 'issued':
        return
    for direction, amount, supplier in [('client_receivable', service.client_total, False), ('supplier_payable', service.supplier_cost, True)]:
        if amount is None or (supplier and not service.supplier_id):
            continue
        key = f'issue:{service.pk}:{direction}'
        obligation = FinancialObligation.objects.select_for_update().filter(tenant_id=service.tenant_id, source_key=key).first()
        if obligation:
            if obligation.original_amount != amount or obligation.currency != service.currency:
                if obligation.paid_amount or AccountingLine.objects.filter(obligation=obligation, active=True).exists():
                    raise ApiError(code='ACCOUNTING_CORRECTION_REQUIRED', message='По услуге уже есть оплата или бухгалтерский документ. Оформите корректировку отдельной операцией.', status_code=409)
                obligation.original_amount, obligation.currency = amount, service.currency
                obligation.version += 1
                obligation.updated_by = user
                obligation.save()
            continue
        legacy = FinancialObligation.objects.filter(tenant_id=service.tenant_id, service=service, direction=direction, aftersale_case__isnull=True, archived_at__isnull=True).exclude(status='cancelled')
        if legacy.exists():
            # Existing independently entered accruals are not silently duplicated.
            if legacy.count() == 1:
                existing = legacy.first()
                if existing.original_amount == amount and existing.currency == service.currency:
                    existing.source_key = key
                    existing.save(update_fields=['source_key'])
                    continue
            raise ApiError(code='ACCRUAL_REQUIRES_RECONCILIATION', message='Для услуги уже заведены начисления. Сверьте их перед изменением оформления.', status_code=409)
        due = timezone.localdate() + timedelta(days=payment_days(service, supplier=supplier))
        if not supplier and service.payment_deadline:
            due = timezone.localdate(service.payment_deadline)
        FinancialObligation.objects.create(tenant_id=service.tenant_id, order=service.order, service=service, direction=direction, currency=service.currency, original_amount=amount, due_date=due, source_key=key, created_by=user)


def cancel_service_obligations(service, user):
    rows = list(FinancialObligation.objects.select_for_update().filter(tenant_id=service.tenant_id, service=service, aftersale_case__isnull=True, archived_at__isnull=True).exclude(status='cancelled'))
    if any(row.paid_amount for row in rows) or AccountingLine.objects.filter(obligation__in=rows, active=True).exists():
        raise ApiError(code='ACCOUNTING_CORRECTION_REQUIRED', message='По услуге есть оплата или бухгалтерский документ. Используйте возврат или корректировку.', status_code=409)
    for row in rows:
        row.status = 'cancelled'
        row.updated_by = user
        row.version += 1
        row.save(update_fields=['status', 'updated_by', 'version', 'updated_at'])
