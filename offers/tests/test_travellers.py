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
