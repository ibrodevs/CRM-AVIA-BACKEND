"""Resolve existing organization policies by specificity, never by client-supplied IDs."""

from django.utils import timezone


def employee_policy(employee, policies=None, departments=None):
    today = timezone.localdate()
    if policies is None:
        policies = list(
            employee.company.travel_policies.filter(archived_at__isnull=True, is_active=True).order_by(
                "-updated_at", "-id"
            )
        )
    active = [
        p
        for p in policies
        if (not p.effective_from or p.effective_from <= today)
        and (not p.effective_to or p.effective_to >= today)
    ]

    def scope_match(kinds, values):
        return next(
            (
                p
                for p in active
                if any(
                    isinstance(s, dict)
                    and (s.get("type") in kinds or s.get("scope") in kinds)
                    and str(s.get("value", "")).casefold() in {str(v).casefold() for v in values if v}
                    for s in p.scopes or []
                )
            ),
            None,
        )

    person = employee.person
    # Existing policy settings support employee names; stable IDs are also accepted.
    policy = scope_match({"person", "employee", "Сотрудник"}, {person.pk, person.full_name, employee.pk})
    if policy:
        return policy, "Индивидуальные условия"
    policy = scope_match(
        {"category", "Категория сотрудника", "Должность"}, {employee.category, employee.position}
    )
    if policy:
        return policy, "Категория / должность"
    department, seen = employee.department, set()
    while department and department.pk not in seen:
        seen.add(department.pk)
        policy = next((p for p in active if p.pk == department.travel_policy_id), None) or scope_match(
            {"department", "Подразделение"}, {department.pk, department.name}
        )
        if policy:
            return policy, f"Подразделение: {department.name}"
        department = departments.get(department.parent_id) if departments is not None else department.parent
    policy = next(
        (
            p
            for p in active
            if not p.scopes
            or any(
                isinstance(s, dict) and (s.get("scope") == "Вся компания" or s.get("type") == "company")
                for s in p.scopes
            )
        ),
        None,
    )
    return (policy, "Организация") if policy else (None, "")


def employee_policy_context(employee, policies=None, departments=None):
    policy, source = employee_policy(employee, policies, departments)
    if not policy:
        return None
    return {
        "id": str(policy.pk),
        "name": policy.name,
        "version": policy.policy_version,
        "source": source,
        "allowed_avia_cabins": policy.allowed_avia_cabins,
        "allowed_airlines": policy.allowed_airlines,
        "allowed_rail_classes": policy.allowed_rail_classes,
        "allowed_hotel_categories": policy.allowed_hotel_categories,
        "price_limits": policy.price_limits,
        "approver_chain": policy.approver_chain,
    }
