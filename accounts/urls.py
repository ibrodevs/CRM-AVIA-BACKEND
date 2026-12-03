from django.urls import path

from accounts import views as v
from accounts.absence import AbsenceDecisionView, AbsenceListView
from accounts.directory import StaffDirectoryView
from accounts.messenger_bindings import MessengerBindingsView, MessengerBindingView
from accounts.order_access import UserOrderAccessView
from accounts.org_structure import (
    OrgCatalogDecisionView,
    OrgCatalogView,
    OrgDecisionView,
    OrgRequestView,
    OrgStructureView,
)
from accounts.profile_views import MyStatisticsView

urlpatterns = [
    path("user-directory/", StaffDirectoryView.as_view(), name="user-directory"),
    path("users/<uuid:user_id>/order-visibility/", UserOrderAccessView.as_view()),
    path("org-structure/catalog/<str:kind>/<int:entry_id>/reject/", OrgCatalogDecisionView.as_view()),
    path("org-structure/", OrgStructureView.as_view()),
    path("org-structure/catalog/<str:kind>/", OrgCatalogView.as_view()),
    path("org-structure/requests/", OrgRequestView.as_view()),
    path("org-structure/requests/<int:request_id>/decision/", OrgDecisionView.as_view()),
    path("me/messenger-bindings/", MessengerBindingsView.as_view()),
    path("me/messenger-bindings/<str:channel>/<str:action>/", MessengerBindingView.as_view()),
    path("absences/", AbsenceListView.as_view()),
    path("absences/<int:absence_id>/decision/", AbsenceDecisionView.as_view()),
    path("public/demo-access/", v.DemoAccessRequestView.as_view(), name="demo-access"),
    path("me/statistics/", MyStatisticsView.as_view(), name="me-statistics"),
    path("me/", v.MeView.as_view(), name="me"),
    path("me/preferences/", v.MePreferencesView.as_view(), name="me-preferences"),
    path("me/avatar/", v.MeAvatarView.as_view(), name="me-avatar"),
    path("users/", v.UserListCreateView.as_view(), name="user-list"),
    path("users/<uuid:user_id>/", v.UserDetailView.as_view(), name="user-detail"),
    path("users/<uuid:user_id>/avatar/", v.UserAvatarView.as_view(), name="user-avatar"),
    path("users/<uuid:user_id>/invite/", v.UserInviteView.as_view(), name="user-invite"),
    path("users/<uuid:user_id>/activate/", v.UserActivateView.as_view(), name="user-activate"),
    path("users/<uuid:user_id>/suspend/", v.UserSuspendView.as_view(), name="user-suspend"),
    path("users/<uuid:user_id>/roles/", v.UserRolesView.as_view(), name="user-roles"),
    path(
        "users/<uuid:user_id>/service-access/", v.UserServiceAccessView.as_view(), name="user-service-access"
    ),
    path("users/<uuid:user_id>/sla/", v.UserSlaView.as_view(), name="user-sla"),
    path("roles/", v.RoleListView.as_view(), name="role-list"),
    path("roles/<uuid:role_id>/", v.RoleDetailView.as_view(), name="role-detail"),
]
