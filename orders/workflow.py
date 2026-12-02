import re

from common.models import WorkspaceSetting
from orders.models import ORDER_TRANSITIONS, Order

NAMESPACE = "order-workflow"
PROTECTED = {"paid", "completed", "cancelled"}
LABELS = {
    "new": "Новое",
    "in_progress": "В работе",
    "awaiting_information": "Ожидается информация",
    "awaiting_supplier": "Ожидается ответ поставщика",
    "proposal_prepared": "КП подготовлено",
    "client_approved": "Согласовано клиентом",
    "booked": "Забронировано",
    "awaiting_confirmation": "Ожидает подтверж.",
    "awaiting_payment": "Ожидание оплаты",
    "paid": "Оплачено",
    "completed": "Завершено",
    "needs_review": "Требует проверки",
    "on_hold": "На паузе",
    "cancelled": "Отменено",
    "data_missing": "Нет данных",
}


def default_workflow():
    return {
        "statuses": [
            {
                "code": code,
                "name": LABELS[code],
                "color": "#15803d"
                if code in {"paid", "completed", "client_approved"}
                else "#b91c1c"
                if code == "cancelled"
                else "#2563eb",
            }
            for code in Order.Status.values
        ],
        "transitions": {str(code): sorted(targets) for code, targets in ORDER_TRANSITIONS.items()},
    }


def workflow_for(tenant_id):
    row = WorkspaceSetting.objects.filter(
        tenant_id=tenant_id, owner__isnull=True, namespace=NAMESPACE
    ).first()
    value = row.value if row else default_workflow()
    return {
        **value,
        "version": row.version if row else 0,
        "statuses": [
            {**s, "system": s["code"] in Order.Status.values, "protected": s["code"] in PROTECTED}
            for s in value["statuses"]
        ],
    }


def status_info(order):
    return next(
        (s for s in workflow_for(order.tenant_id)["statuses"] if s["code"] == order.status),
        {"name": order.get_status_display(), "color": "#64748b"},
    )


def transitions_for(order):
    return set(workflow_for(order.tenant_id)["transitions"].get(order.status, []))


def validate_workflow(data, tenant_id):
    from rest_framework import serializers

    statuses = data.get("statuses")
    graph = data.get("transitions")
    if not isinstance(statuses, list) or not 1 <= len(statuses) <= 100 or not isinstance(graph, dict):
        raise serializers.ValidationError("Нужны список статусов и схема переходов (до 100 статусов)")
    cleaned, codes, names = [], set(), set()
    for item in statuses:
        if not isinstance(item, dict):
            raise serializers.ValidationError("Некорректный статус")
        code, name, color = (
            str(item.get("code", "")),
            str(item.get("name", "")).strip(),
            str(item.get("color", "")),
        )
        if code not in Order.Status.values and not re.fullmatch(r"custom_[a-z0-9_]{1,17}", code):
            raise serializers.ValidationError(
                "Код собственного статуса должен начинаться с custom_ и содержать не более 24 символов"
            )
        if (
            code in codes
            or not name
            or len(name) > 80
            or name.casefold() in names
            or not re.fullmatch(r"#[0-9a-fA-F]{6}", color)
        ):
            raise serializers.ValidationError("Названия и коды должны быть уникальны; цвет — #RRGGBB")
        codes.add(code)
        names.add(name.casefold())
        cleaned.append({"code": code, "name": name, "color": color.lower()})
    if set(Order.Status.values) - codes:
        raise serializers.ValidationError("Системные статусы нельзя удалять или менять их коды")
    used = set(Order.objects.filter(tenant_id=tenant_id).values_list("status", flat=True))
    if used - codes:
        raise serializers.ValidationError("Нельзя удалить статус, используемый в заказах")
    if set(graph) != codes:
        raise serializers.ValidationError("Схема должна содержать каждый статус")
    result = {}
    for code, targets in graph.items():
        if not isinstance(targets, list) or any(
            not isinstance(t, str) or t not in codes or t == code for t in targets
        ):
            raise serializers.ValidationError("Недопустимый переход")
        result[code] = sorted(set(targets))
        if code in PROTECTED and set(targets) != ORDER_TRANSITIONS[code]:
            raise serializers.ValidationError("Переходы защищённых системных статусов нельзя изменять")
    return {"statuses": cleaned, "transitions": result}
