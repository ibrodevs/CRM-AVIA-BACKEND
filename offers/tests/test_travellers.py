# ruff: noqa: F811
import copy

import pytest
from rest_framework.test import APIClient

from common.errors import ApiError
from crm.models import Company, Department, Employee, Person
from offers.models import Proposal, ProposalPublication
from offers.tests.test_proposals import order  # noqa: F401
from offers.tests.test_workspace import post, prepared  # noqa: F401
from offers.travellers import normalize_role, normalize_travellers

pytestmark = pytest.mark.django_db


def make_proposal(tenant, admin_user):
    return Proposal.objects.create(tenant=tenant, number="KP-PEOPLE", created_by=admin_user, currency="RUB")


def test_sources_are_verified_and_department_choices_deduplicate(tenant, admin_user):
    proposal = make_proposal(tenant, admin_user)
    company = Company.objects.create(tenant=tenant, legal_name="Компания")
    first = Department.objects.create(tenant=tenant, company=company, name="Отдел А")
    second = Department.objects.create(tenant=tenant, company=company, name="Отдел Б")
    people = [
        Person.objects.create(tenant=tenant, surname=name, given_name="Иван") for name in ("Один", "Два")
    ]
    for person, dept in zip(people, (first, second), strict=True):
        Employee.objects.create(tenant=tenant, company=company, department=dept, person=person)
    raw = [
        {
            "person_id": str(person.pk),
            "name": "Подмена имени",
            "source": {"type": "organization", "id": str(company.pk)},
        }
        for person in people
    ]
    result = normalize_travellers(raw + raw[:1], proposal, user=admin_user, required=True)
    assert len(result) == 2
    assert result[0]["name"] == people[0].full_name
    assert result[1]["source"]["department_id"] == str(second.pk)
    with pytest.raises(ApiError, match="Смешанный"):
        normalize_travellers(
            raw
            + [
                {
                    "person_id": str(
                        Person.objects.create(tenant=tenant, surname="Третий", given_name="Иван").pk
                    ),
                    "source": {"type": "person"},
                }
            ],
            proposal,
        )
    with pytest.raises(ApiError):
        normalize_travellers(
            [{"person_id": str(people[0].pk), "source": {"type": "order", "id": str(company.pk)}}],
            proposal,
            user=admin_user,
        )


def test_people_are_required_and_roles_do_not_implicitly_select_anyone(tenant, other_tenant, admin_user):
    proposal = make_proposal(tenant, admin_user)
    own = Person.objects.create(tenant=tenant, surname="Контакт", given_name="Иван")
    foreign = Person.objects.create(tenant=other_tenant, surname="Чужой", given_name="Иван")
    assert normalize_role({"type": "person", "id": str(own.pk)}, proposal, contact=True)["id"] == str(own.pk)
    with pytest.raises(ApiError):
        normalize_travellers([], proposal, required=True)
    with pytest.raises(ApiError):
        normalize_travellers([{"person_id": str(foreign.pk)}], proposal)
    with pytest.raises(ApiError):
        normalize_role({"type": "person", "id": str(foreign.pk)}, proposal)


def test_create_rejects_count_only_and_saves_concrete_people_atomically(admin_client, tenant):
    before = Proposal.objects.count()
    response = admin_client.post(
        "/api/v1/proposals/", {"currency": "RUB", "brief": {"travellers": []}}, format="json"
    )
    assert response.status_code == 400
    assert Proposal.objects.count() == before
    person = Person.objects.create(tenant=tenant, surname="Пассажир", given_name="Анна")
    response = admin_client.post(
        "/api/v1/proposals/",
        {
            "currency": "RUB",
            "recipient": "Компания-получатель",
            "brief": {"travellers": [{"person_id": str(person.pk)}]},
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    assert response.json()["recipient"] == "Компания-получатель"
    assert response.json()["brief"]["travellers"][0]["person_id"] == str(person.pk)


def test_versions_keep_people_private_and_new_roster_requires_new_approval(admin_client, tenant, prepared):
    path, value, public = prepared
    selected = post(public, value, "selection", option_ids=["a", "h"], package_id="p").json()
    final = admin_client.post(
        path + "/publish/", {"version": selected["version"], "final": True}, format="json"
    ).json()
    value = post(public, final, "approval", option_ids=["a", "h"], package_id="p").json()
    value = admin_client.get(path + "/workspace/").json()
    before = copy.deepcopy(value["draft"]["travellers"])
    person = Person.objects.create(tenant=tenant, surname="Другой", given_name="Иван")
    draft = copy.deepcopy(value["draft"])
    draft["travellers"] = [{"person_id": str(person.pk), "source": {"type": "person"}}]
    saved = admin_client.put(
        path + "/workspace/", {"version": value["version"], "draft": draft}, format="json"
    )
    assert saved.status_code == 200, saved.json()
    assert saved.json()["draft"]["travellers"][0]["person_id"] == str(person.pk)
    old = ProposalPublication.objects.get(
        workspace__proposal_id=path.split("/")[-1], revision=value["revision"]
    )
    assert old.payload["travellers"] == before
    customer = APIClient().get(public + "/").json()["payload"]
    assert "travellers" not in customer and "contact_ref" not in customer and "payer_ref" not in customer
    assert customer["traveller_count"] == 1
    # Old consent cannot prepare changed people, even if prices are identical.
    changed = admin_client.post(
        path + "/prepare-services/", {"version": saved.json()["version"]}, format="json"
    )
    assert changed.status_code == 409


def test_prepared_services_use_only_selected_people_and_never_duplicate_links(admin_client, prepared):
    from orders.models import OrderParticipant
    from services.models import ServicePassenger

    path, value, public = prepared
    selected = post(public, value, "selection", option_ids=["a", "h"], package_id="p").json()
    final = admin_client.post(
        path + "/publish/", {"version": selected["version"], "final": True}, format="json"
    ).json()
    approved = post(public, final, "approval", option_ids=["a", "h"], package_id="p").json()
    response = admin_client.post(path + "/prepare-services/", {"version": approved["version"]}, format="json")
    assert response.status_code == 200, response.json()
    expected = value["draft"]["travellers"][0]["person_id"]
    assert set(
        str(pid) for pid in ServicePassenger.objects.values_list("participant__person_id", flat=True)
    ) == {expected}
    assert OrderParticipant.objects.filter(person_id=expected).count() == 1
    repeated = admin_client.post(
        path + "/prepare-services/", {"version": response.json()["version"]}, format="json"
    )
    assert repeated.status_code == 200, repeated.json()
    assert ServicePassenger.objects.count() == 2


def test_deferred_people_create_resumable_draft_but_cannot_publish(admin_client, tenant):
    company = Company.objects.create(tenant=tenant, legal_name="Новая компания без сотрудников")
    reference = {"type": "company", "id": str(company.pk)}
    response = admin_client.post(
        "/api/v1/proposals/",
        {
            "currency": "RUB",
            "purpose": "Новая поездка",
            "recipient": company.legal_name,
            "brief": {"travellers": [], "travellers_deferred": True, "recipient_ref": reference},
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    path = f"/api/v1/proposals/{response.json()['id']}"
    draft = admin_client.get(path + "/workspace/").json()
    assert draft["draft"]["recipient_ref"] == reference
    assert draft["draft"]["travellers_deferred"] is True
    saved = admin_client.put(
        path + "/workspace/", {"version": draft["version"], "draft": draft["draft"]}, format="json"
    )
    assert saved.status_code == 200, saved.json()
    publication = admin_client.post(path + "/publish/", {"version": saved.json()["version"]}, format="json")
    assert publication.status_code == 400
    assert not ProposalPublication.objects.filter(workspace__proposal_id=response.json()["id"]).exists()
    person = Person.objects.create(tenant=tenant, surname="Новый", given_name="Сотрудник")
    Employee.objects.create(tenant=tenant, company=company, person=person)
    from offers.tests.test_workspace import payload

    complete = {
        **payload(),
        "recipient_ref": reference,
        "travellers_deferred": True,
        "travellers": [
            {"person_id": str(person.pk), "source": {"type": "organization", "id": str(company.pk)}}
        ],
    }
    saved = admin_client.put(
        path + "/workspace/", {"version": saved.json()["version"], "draft": complete}, format="json"
    )
    assert saved.status_code == 200, saved.json()
    assert saved.json()["draft"]["travellers_deferred"] is False
    assert (
        admin_client.post(path + "/publish/", {"version": saved.json()["version"]}, format="json").status_code
        == 200
    )


@pytest.mark.parametrize("deferred", [False, "true", 1])
def test_deferral_requires_explicit_boolean(admin_client, deferred):
    response = admin_client.post(
        "/api/v1/proposals/", {"brief": {"travellers": [], "travellers_deferred": deferred}}, format="json"
    )
    assert response.status_code == 400


def test_company_scope_cannot_be_bypassed_by_person_or_foreign_company_source(admin_client, tenant):
    company = Company.objects.create(tenant=tenant, legal_name="Получатель")
    other = Company.objects.create(tenant=tenant, legal_name="Другая компания")
    outsider = Person.objects.create(tenant=tenant, surname="Посторонний", given_name="Иван")
    Employee.objects.create(tenant=tenant, company=other, person=outsider)
    for source in [
        {"type": "person"},
        {"type": "organization", "id": str(other.pk)},
        {"type": "organization", "id": str(company.pk)},
    ]:
        before = Proposal.objects.count()
        response = admin_client.post(
            "/api/v1/proposals/",
            {
                "brief": {
                    "recipient_ref": {"type": "company", "id": str(company.pk)},
                    "travellers": [{"person_id": str(outsider.pk), "source": source}],
                }
            },
            format="json",
        )
        assert response.status_code == 400, response.json()
        assert Proposal.objects.count() == before


def test_saved_company_scope_preserves_previous_roster_when_new_recipient_conflicts(
    admin_client, tenant, admin_user
):
    proposal = make_proposal(tenant, admin_user)
    company = Company.objects.create(tenant=tenant, legal_name="Первая")
    other = Company.objects.create(tenant=tenant, legal_name="Вторая")
    roster = []
    for index in range(2):
        department = Department.objects.create(tenant=tenant, company=company, name=f"Отдел {index}")
        person = Person.objects.create(tenant=tenant, surname=f"Сотрудник {index}", given_name="Иван")
        Employee.objects.create(tenant=tenant, company=company, person=person, department=department)
        roster.append({"person_id": str(person.pk), "source": {"type": "person"}})
    path = f"/api/v1/proposals/{proposal.pk}/workspace/"
    initial = admin_client.get(path).json()
    draft = {
        **initial["draft"],
        "recipient_ref": {"type": "company", "id": str(company.pk)},
        "travellers": roster,
    }
    saved = admin_client.put(path, {"version": initial["version"], "draft": draft}, format="json")
    assert saved.status_code == 200, saved.json()
    assert all(row["source"]["id"] == str(company.pk) for row in saved.json()["draft"]["travellers"])
    bypass = copy.deepcopy(saved.json()["draft"])
    bypass.pop("recipient_ref")
    outsider = Person.objects.create(tenant=tenant, surname="Посторонний", given_name="Иван")
    bypass["travellers"] = [{"person_id": str(outsider.pk), "source": {"type": "person"}}]
    assert (
        admin_client.put(
            path, {"version": saved.json()["version"], "draft": bypass}, format="json"
        ).status_code
        == 400
    )
    changed = {**saved.json()["draft"], "recipient_ref": {"type": "company", "id": str(other.pk)}}
    rejected = admin_client.put(path, {"version": saved.json()["version"], "draft": changed}, format="json")
    assert rejected.status_code == 400
    assert admin_client.get(path).json()["draft"] == saved.json()["draft"]
    # Explicitly clearing people permits saving the new company without losing the old revision.
    changed.update(travellers=[], travellers_deferred=True)
    assert (
        admin_client.put(
            path, {"version": saved.json()["version"], "draft": changed}, format="json"
        ).status_code
        == 200
    )


def test_corporate_order_always_limits_people_to_its_company(admin_client, tenant, admin_user):
    from orders.models import Order

    company = Company.objects.create(tenant=tenant, legal_name="Компания заказа")
    order = Order.objects.create(
        tenant=tenant, number="ORD-SCOPE", client_company=company, created_by=admin_user
    )
    outsider = Person.objects.create(tenant=tenant, surname="Не сотрудник", given_name="Иван")
    response = admin_client.post(
        "/api/v1/proposals/",
        {
            "order": str(order.pk),
            "brief": {"travellers": [{"person_id": str(outsider.pk), "source": {"type": "person"}}]},
        },
        format="json",
    )
    assert response.status_code == 400, response.json()


def test_corporate_order_and_recipient_cannot_reference_different_companies(admin_client, tenant, admin_user):
    from orders.models import Order

    company = Company.objects.create(tenant=tenant, legal_name="Компания заказа")
    other = Company.objects.create(tenant=tenant, legal_name="Другой получатель")
    order = Order.objects.create(
        tenant=tenant, number="ORD-COMPANY-MISMATCH", client_company=company, created_by=admin_user
    )
    response = admin_client.post(
        "/api/v1/proposals/",
        {
            "order": str(order.pk),
            "brief": {
                "recipient_ref": {"type": "company", "id": str(other.pk)},
                "travellers": [],
                "travellers_deferred": True,
            },
        },
        format="json",
    )
    assert response.status_code == 400
    assert "не совпадает" in str(response.json())
