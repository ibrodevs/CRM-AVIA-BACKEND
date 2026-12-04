"""Explicit proposal travellers and independent roles; never derive them from the recipient."""

from django.core.exceptions import ValidationError

from crm.models import Company, Employee, Person
from orders.models import OrderParticipant


def traveller_company_id(proposal, reference=None):
    """Company scope comes from the recipient/order, never from a supplied roster."""
    from offers.workspace import fail

    order_company = proposal.order.client_company_id if proposal.order_id else None
    recipient_company = None
    if isinstance(reference, dict) and reference.get("type") == "company":
        try:
            company = Company.objects.filter(
                pk=reference.get("id"), tenant_id=proposal.tenant_id, archived_at__isnull=True
            ).first()
        except (ValidationError, ValueError, TypeError):
            company = None
        if not company:
            fail("Получатель недоступен в вашей организации")
        recipient_company = company.pk
    if order_company and recipient_company and order_company != recipient_company:
        fail("Компания получателя не совпадает с компанией связанного заказа")
    company_id = order_company or recipient_company
    return str(company_id) if company_id else None


def normalize_travellers(raw, proposal, *, user=None, required=False, company_id=None):
    from offers.workspace import fail
    from orders.selectors import get_order_or_404

    if not isinstance(raw, list) or len(raw) > 500:
        fail("Список командируемых должен содержать не более 500 человек")
    company_id = company_id or traveller_company_id(proposal)
    result, seen, contexts = [], set(), set()
    for row in raw:
        if not isinstance(row, dict):
            fail("Некорректная карточка командируемого")
        try:
            person = Person.objects.filter(
                pk=row.get("person_id"), tenant_id=proposal.tenant_id, archived_at__isnull=True
            ).first()
        except (ValidationError, ValueError, TypeError):
            person = None
        if not person:
            fail("Командируемый недоступен в вашей организации")
        if str(person.pk) in seen:
            continue
        source = row.get("source") or {"type": "person"}
        if not isinstance(source, dict) or source.get("type") not in {"organization", "order", "person"}:
            fail("Некорректный источник командируемого")
        kind, source_id = source["type"], source.get("id")
        origin = {"type": kind}
        try:
            if kind == "organization":
                employee = (
                    Employee.objects.select_related("company", "department", "department__travel_policy")
                    .filter(
                        tenant_id=proposal.tenant_id,
                        company_id=source_id,
                        company__archived_at__isnull=True,
                        person=person,
                        archived_at__isnull=True,
                    )
                    .exclude(status="removed")
                    .first()
                )
                if not employee:
                    fail("Сотрудник не принадлежит выбранной организации")
                origin.update(
                    id=str(employee.company_id),
                    label=employee.company.short_name or employee.company.legal_name,
                    department_id=str(employee.department_id) if employee.department_id else None,
                    department=employee.department.name if employee.department_id else "",
                )
                if (
                    employee.department_id
                    and employee.department.travel_policy_id
                    and employee.department.travel_policy.is_active
                    and employee.department.travel_policy.archived_at is None
                ):
                    policy = employee.department.travel_policy
                    origin.update(policy_id=str(policy.pk), policy_version=policy.policy_version)
            elif kind == "order":
                if user is not None:
                    get_order_or_404(user, source_id)
                member = (
                    OrderParticipant.objects.select_related("order")
                    .filter(
                        tenant_id=proposal.tenant_id,
                        order_id=source_id,
                        person=person,
                        archived_at__isnull=True,
                    )
                    .exclude(status="removed")
                    .first()
                )
                if not member:
                    fail("Командируемый не найден в выбранном заказе")
                origin.update(id=str(member.order_id), label=member.order.number)
        except (ValidationError, ValueError, TypeError):
            fail("Некорректный источник командируемого")
        if company_id:
            employee = (
                Employee.objects.select_related("company", "department", "department__travel_policy")
                .filter(
                    tenant_id=proposal.tenant_id,
                    company_id=company_id,
                    person=person,
                    company__archived_at__isnull=True,
                    archived_at__isnull=True,
                )
                .exclude(status="removed")
                .first()
            )
            if not employee:
                fail(
                    "Для КП компании можно выбрать только её сотрудников. Добавьте сотрудника в компанию или отложите выбор командируемых"
                )
            # A valid person/order source cannot bypass the recipient's company policy.
            kind = "organization"
            origin = {
                "type": kind,
                "id": company_id,
                "label": employee.company.short_name or employee.company.legal_name,
                "department_id": str(employee.department_id) if employee.department_id else None,
                "department": employee.department.name if employee.department_id else "",
            }
            if employee.department_id:
                policy = employee.department.travel_policy
                if policy and policy.is_active and policy.archived_at is None:
                    origin.update(policy_id=str(policy.pk), policy_version=policy.policy_version)
        contexts.add((kind, str(origin.get("id", ""))))
        if len(contexts) > 1:
            fail(
                "Смешанный состав из разных источников пока не согласован. Выберите одну организацию, заказ или справочник физлиц"
            )
        if str(person.pk) in seen:
            continue
        seen.add(str(person.pk))
        result.append(
            {
                "person_id": str(person.pk),
                "name": person.full_name,
                "birth_date": person.birth_date.isoformat() if person.birth_date else "",
                "source": origin,
            }
        )
    if required and not result:
        fail("Выберите хотя бы одного командируемого")
    return result


def normalize_role(raw, proposal, *, contact=False):
    from offers.workspace import fail

    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("type") not in ({"person"} if contact else {"person", "company"}):
        fail("Некорректная привязка контактного лица или плательщика")
    model = Person if raw["type"] == "person" else Company
    try:
        instance = model.objects.filter(
            pk=raw.get("id"), tenant_id=proposal.tenant_id, archived_at__isnull=True
        ).first()
    except (ValidationError, ValueError, TypeError):
        instance = None
    if not instance:
        fail("Контактное лицо или плательщик недоступны в вашей организации")
    return {
        "type": raw["type"],
        "id": str(instance.pk),
        "label": instance.full_name
        if contact or raw["type"] == "person"
        else instance.short_name or instance.legal_name,
    }
