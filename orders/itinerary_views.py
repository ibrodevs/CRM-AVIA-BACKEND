from django.db.models import Q
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_permission, require
from common.models import AuditEvent
from common.pagination import DefaultPagination
from documents.selectors import documents_visible_to
from documents.serializers import DocumentSerializer
from orders.selectors import get_order_or_404
from orders.serializers import RouteSerializer, order_finance_summary


def itinerary_history(user, order):
    resources = Q(resource_type="Order", resource_id=str(order.pk))
    if route := getattr(order, "route", None):
        resources |= Q(resource_type="Route", resource_id=str(route.pk))
    resources |= Q(resource_type="OrderService", resource_id__in=[str(value) for value in order.services.values_list("pk", flat=True)])
    resources |= Q(resource_type="Proposal", resource_id__in=[str(value) for value in order.proposals.values_list("pk", flat=True)])
    return AuditEvent.objects.filter(resources, tenant_id=user.tenant_id).select_related("actor").order_by("-occurred_at", "id")


def history_row(row):
    from common.audit_views import AuditEventSerializer

    return {"id": str(row.pk), "resource_type": row.resource_type, "resource_id": row.resource_id,
            "resource_label": AuditEventSerializer().get_resource_label(row), "action": row.action, "occurred_at": row.occurred_at,
            "actor_name": (row.actor.get_full_name() or row.actor.email) if row.actor_id else "Система", "reason": row.reason}


class ItineraryDetailView(APIView):
    permission_classes = [require("orders.view")]

    def get(self, request, order_id):
        order = get_order_or_404(request.user, order_id)
        route = getattr(order, "route", None)
        services = list(order.services.filter(archived_at__isnull=True).select_related("supplier").prefetch_related("passengers"))
        starts = [s.starts_at or s.ends_at for s in services if s.starts_at or s.ends_at]
        ends = [s.ends_at or s.starts_at for s in services if s.ends_at or s.starts_at]
        participants = order.participants.filter(status="active").select_related("person")
        can_documents = has_permission(request.user, "documents.view")
        can_finance = has_permission(request.user, "finance.view")
        return Response({
            "order": {"id": str(order.pk), "number": order.number, "status": order.status,
                      "planned_start": order.planned_start, "planned_end": order.planned_end,
                      "client_name": str(order.client_company) if order.client_company_id else order.client_person.full_name if order.client_person_id else ""},
            "route": RouteSerializer(route).data if route else None,
            "starts_at": min(starts) if starts else None,
            "ends_at": max(ends) if ends else None,
            "participants": [{"id": str(p.pk), "person": str(p.person_id) if p.person_id else None,
                              "name": p.person.full_name if p.person_id else (p.guest_snapshot or {}).get("full_name") or (p.guest_snapshot or {}).get("name", ""),
                              "role": p.role} for p in participants],
            "services": [{"id": str(s.pk), "kind": s.kind, "title": s.title, "status": s.status,
                          "supplier_name": s.supplier.name if s.supplier_id else "", "starts_at": s.starts_at, "ends_at": s.ends_at,
                          "currency": s.currency, "client_total": str(s.client_total) if s.client_total is not None and can_finance else None,
                          "participant_ids": [str(p.participant_id) for p in s.passengers.all() if p.status == "active"]} for s in services],
            "documents": DocumentSerializer(documents_visible_to(request.user).filter(order=order).order_by("-created_at"), many=True).data if can_documents else [],
            "finance": order_finance_summary(order) if can_finance else None,
            "access": {"documents": can_documents, "finance": can_finance},
        })


class ItineraryHistoryView(GenericAPIView):
    permission_classes = [require("orders.view")]
    pagination_class = DefaultPagination

    def get(self, request, order_id):
        order = get_order_or_404(request.user, order_id)
        page = self.paginate_queryset(itinerary_history(request.user, order))
        return self.get_paginated_response([history_row(row) for row in page])
