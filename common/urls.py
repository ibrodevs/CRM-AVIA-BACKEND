from django.urls import path

from common.audit_views import AuditEventListView
from common.drafts import DraftDetailView, DraftListView
from common.filter_views import SavedFilterDetailView, SavedFilterListView
from common.views import (
    EventFeedView,
    JobCancelView,
    JobDetailView,
    WorkspaceActionListCreateView,
    WorkspaceSettingView,
)

urlpatterns = [
    path("saved-filters/", SavedFilterListView.as_view()),
    path("saved-filters/<uuid:filter_id>/", SavedFilterDetailView.as_view()),
    path("audit-events/", AuditEventListView.as_view(), name="audit-event-list"),
    path("work-drafts/", DraftListView.as_view()),
    path("work-drafts/<uuid:pk>/", DraftDetailView.as_view()),
    path("events/", EventFeedView.as_view(), name="event-feed"),
    path("jobs/<uuid:job_id>/", JobDetailView.as_view(), name="job-detail"),
    path("jobs/<uuid:job_id>/cancel/", JobCancelView.as_view(), name="job-cancel"),
    path("workspace-settings/<str:namespace>/", WorkspaceSettingView.as_view(), name="workspace-setting"),
    path("workspace-actions/", WorkspaceActionListCreateView.as_view(), name="workspace-actions"),
]
