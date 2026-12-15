from django.db.models import Q

from accounts.permissions import has_permission
from common.errors import ApiError
from documents.models import Document
from orders.selectors import orders_visible_to


def documents_visible_to(user):
    queryset = Document.objects.filter(tenant_id=user.tenant_id, archived_at__isnull=True)
    visible_orders = orders_visible_to(user).filter(archived_at__isnull=True)
    queryset = queryset.filter(Q(order__isnull=True) | Q(order__in=visible_orders)).filter(
        Q(service__isnull=True) | Q(service__order__in=visible_orders)
    )
    if not has_permission(user, "documents.view_sensitive"):
        allowed = Q(is_confidential=False)
        if has_permission(user, "finance.view"):
            allowed |= Q(metadata__accounting=True)
        queryset = queryset.filter(allowed)
    return queryset


def get_document_or_404(user, document_id) -> Document:
    document = documents_visible_to(user).filter(pk=document_id).first()
    if document is None:
        raise ApiError(code="NOT_FOUND", message="Документ не найден", status_code=404)
    return document
