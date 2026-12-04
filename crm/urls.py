from django.urls import path

from crm import views as v
from crm.company_finance_safe_view import CompanyFinancialConditionsView
from crm.company_lookup import CompanyLookupView
from crm.employee_views import EmployeeDetailView, EmployeeListView, EmployeeOrdersView
from crm.fee_resolution_views import ServiceFeeResolveView
from crm.merge_views import PersonMergeView
from crm.person_document_ocr_view import PersonDocumentRecognizeView
from crm.person_record_views import PersonDocumentDetailView, PersonLoyaltyCardDetailView

urlpatterns = [
    path("persons/<uuid:person_id>/documents/<uuid:document_id>/", PersonDocumentDetailView.as_view(), name="person-document-detail"),
    path("persons/<uuid:person_id>/loyalty-cards/<uuid:card_id>/", PersonLoyaltyCardDetailView.as_view(), name="person-loyalty-detail"),
    path("employees/", EmployeeListView.as_view(), name="employee-list"),
    path("employees/<uuid:employee_id>/", EmployeeDetailView.as_view(), name="employee-detail"),
    path("employees/<uuid:employee_id>/orders/", EmployeeOrdersView.as_view(), name="employee-orders"),
    path("persons/", v.PersonListCreateView.as_view(), name="person-list"),
    path("persons/<uuid:person_id>/", v.PersonDetailView.as_view(), name="person-detail"),
    path("persons/<uuid:person_id>/merge/", PersonMergeView.as_view(), name="person-merge"),
    path("persons/<uuid:person_id>/documents/", v.PersonDocumentsView.as_view(), name="person-documents"),
    path(
        "persons/<uuid:person_id>/loyalty-cards/",
        v.PersonLoyaltyCardsView.as_view(),
        name="person-loyalty-cards",
    ),
    path(
        "person-documents/recognize/",
        PersonDocumentRecognizeView.as_view(),
        name="person-document-recognize",
    ),
    path("clients/<uuid:client_id>/", v.ClientDetailView.as_view(), name="client-detail"),
    path("clients/", v.ClientListCreateView.as_view(), name="client-list"),
    path("companies/", v.CompanyListCreateView.as_view(), name="company-list"),
    path("companies/lookup/", CompanyLookupView.as_view(), name="company-lookup"),
    path("companies/<uuid:company_id>/", v.CompanyDetailView.as_view(), name="company-detail"),
    path(
        "companies/<uuid:company_id>/financial-conditions/",
        CompanyFinancialConditionsView.as_view(),
        name="company-financial-conditions",
    ),
    path(
        "companies/<uuid:company_id>/employees/", v.CompanyEmployeesView.as_view(), name="company-employees"
    ),
    path(
        "companies/<uuid:company_id>/employees/import/",
        v.CompanyEmployeesImportView.as_view(),
        name="company-employees-import",
    ),
    path(
        "companies/<uuid:company_id>/employees/<uuid:employee_id>/",
        v.CompanyEmployeeDetailView.as_view(),
        name="company-employee-detail",
    ),
    path(
        "companies/<uuid:company_id>/departments/",
        v.CompanyDepartmentsView.as_view(),
        name="company-departments",
    ),
    path(
        "companies/<uuid:company_id>/departments/<uuid:department_id>/",
        v.CompanyDepartmentDetailView.as_view(),
        name="company-department-detail",
    ),
    path(
        "companies/<uuid:company_id>/contracts/", v.CompanyContractsView.as_view(), name="company-contracts"
    ),
    path(
        "contracts/<uuid:contract_id>/agreements/",
        v.ContractAgreementsView.as_view(),
        name="contract-agreements",
    ),
    path(
        "companies/<uuid:company_id>/settlement/",
        v.CompanySettlementView.as_view(),
        name="company-settlement",
    ),
    path("fee-templates/", v.FeeTemplateListCreateView.as_view(), name="fee-templates"),
    path("service-fee/resolve/", ServiceFeeResolveView.as_view(), name="service-fee-resolve"),
]
