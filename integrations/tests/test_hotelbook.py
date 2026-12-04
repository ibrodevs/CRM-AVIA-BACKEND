"""Gateway fixtures follow HB Pro OpenAPI 2026.09.23, not a mock-provider API."""

import io
import json
from copy import deepcopy
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest
from django.core.cache import cache
from django.core.management import call_command

from booking.models import BookingWorkflowItem
from crm.models import Person, PersonDocument
from integrations.adapters import AdapterContext, AdapterError, get_adapter
from integrations.hotelbook import TEST_HOTELS, HotelbookAdapter
from integrations.models import IntegrationLog
from services.models import OrderService, ServiceOffer
from suppliers.models import Supplier, SupplierCredential, SupplierMarkupRule

pytestmark = pytest.mark.django_db
SEARCH_ID = "019a04ef-24a4-7000-8000-000000000001"
ITEM_ID = "0a04ef24-24a4-4000-8000-000000000001"


def offer(hotel_id=1251539):
    return {
        "offerId": "opaque-rate-key",
        "hotelId": hotel_id,
        "checkIn": "2027-03-10",
        "checkOut": "2027-03-12",
        "price": {"amount": 120.25, "currency": "EUR"},
        "confirmationMode": "ONLINE",
        "meal": {"mealTypeId": 10, "description": "Breakfast"},
        "roomGroupName": "Double",
        "rooms": [
            {
                "hash": "opaque-room-hash",
                "providerRoomId": "vendor-room",
                "roomInfoId": "hb-room",
                "roomName": "Standard Double",
                "adults": 1,
                "children": [],
                "quantity": 1,
                "quota": 3,
                "beds": [{"name": "Double", "quantity": 1, "places": 2}],
            }
        ],
        "finePolicies": {
            "cancel": [{"from": "2027-03-08T12:00:00+01:00", "price": {"amount": 120.25, "currency": "EUR"}}],
            "change": [],
            "noShow": {"amount": 120.25, "currency": "EUR"},
        },
        "isCyrillicGuestNameAllowed": False,
        "isEndCustomerNeeded": False,
    }


class Gateway:
    """A controllable HTTP boundary with real paths, auth and response envelopes."""

    def __init__(self):
        self.calls = []
        self.current = offer()
        self.pages = None
        self.item_status = "CONFIRMED"
        self.cancel_status = "CANCELED"
        self.items = [ITEM_ID]
        self.failure = None
        self.fail_once_auth = False
        self.order_has_items = True
        self.search_rooms = [{"adults": 1, "quantity": 1}]
        self.check_out = "2027-03-12"
        self.book_rooms = None

    def open(self, request, timeout):
        url = urlparse(request.full_url)
        body = json.loads(request.data) if request.data else None
        self.calls.append((request.method, url.path, parse_qs(url.query), body, dict(request.header_items())))
        assert timeout > 0
        if url.path.endswith("/gateway/login"):
            assert body == {"login": "fixture-login", "password": "fixture-password"}
            response = {"token": "fixture-jwt"}
        else:
            assert request.get_header("Authorization") == "Bearer fixture-jwt"
            if self.fail_once_auth:
                self.fail_once_auth = False
                self.raise_error(request, 401, "ERR013#4")
            if self.failure and url.path.endswith(self.failure[0]):
                error = self.failure[1]
                if isinstance(error, Exception):
                    raise error
                self.raise_error(request, error[0], error[1])
            if url.path.endswith("/hotel/gateway/search"):
                assert request.method == "POST"
                assert body["checkIn"] == "2027-03-10" and body["checkOut"] == self.check_out
                assert body["citizenshipId"] == 77
                assert body["rooms"] == self.search_rooms
                response = {"searchId": SEARCH_ID, "state": "IN_PROCESS"}
            elif "/hotel/gateway/results/" in url.path:
                assert request.method == "GET"
                response = (
                    self.pages.pop(0)
                    if self.pages
                    else {"finished": True, "totalOffers": 1, "searchOffers": [deepcopy(self.current)]}
                )
            elif url.path.endswith("/search/details"):
                assert body["searchId"] == SEARCH_ID and body["offerId"] == "opaque-rate-key"
                assert set(body) <= {"searchId", "offerId", "earlyArrivalTime", "lateDepartureTime"}
                response = deepcopy(self.current)
            elif "/dict/gateway/hotel/hotels/" in url.path:
                hotel_id = int(url.path.rsplit("/", 1)[1])
                response = {
                    "id": hotel_id,
                    "name": TEST_HOTELS[hotel_id],
                    "cityId": 42,
                    "details": {"address": "Fixture Street 1"},
                }
            elif url.path.endswith("/geo/countries"):
                response = [{"id": 77, "alpha2": "KG", "name": "Kyrgyzstan", "trash": False}]
            elif url.path.endswith("/hotel/remarks"):
                response = [
                    {"id": 7, "title": "Тихий номер", "trash": False, "dataType": "NONE"},
                    {"id": 10, "title": "Контакт: {value}", "trash": False, "dataType": "STRING"},
                    {"id": 1, "title": "Время заезда", "trash": False, "dataType": "DATETIME"},
                    {"id": 2, "title": "Удалено", "trash": True, "dataType": "NONE"},
                ]
            elif url.path.endswith("/geo/cities"):
                response = [{"id": 42, "name": "Fixture City", "trash": False}]
            elif url.path.endswith("/order/gateway/orders") and request.method == "POST":
                assert {"clientOrderId", "payForm", "contactInfo"} <= set(body)
                if self.current.get("isEndCustomerNeeded"):
                    assert body["customer"] == {"type": "PRIVATE"}
                assert body["payForm"] == "CASHLESS"
                response = {"orderId": 4321}
            elif url.path.endswith("/hotel/gateway/book"):
                assert body["orderId"] == 4321
                assert body["price"] == self.current["price"]["amount"] and body["currency"] == "EUR"
                if self.book_rooms:
                    for actual, expected in zip(body["rooms"], self.book_rooms, strict=True):
                        assert actual["hash"] == expected["hash"]
                        assert sorted(actual["guests"], key=lambda g: g["lastName"]) == sorted(
                            expected["guests"], key=lambda g: g["lastName"]
                        )
                assert self.book_rooms or body["rooms"] == (
                    self.book_rooms
                    or [
                        {
                            "hash": "opaque-room-hash",
                            "guests": [
                                {
                                    "firstName": "PETR",
                                    "lastName": "IVANOV",
                                    "gender": "M",
                                    "citizenship": 77,
                                    "isChild": False,
                                }
                            ],
                        }
                    ]
                )
                assert body["confirmationMode"] == self.current["confirmationMode"]
                response = {"items": [self.booking_item(i) for i in self.items]}
            elif url.path.endswith("/order/gateway/orders/4321"):
                response = {
                    "orderId": 4321,
                    "items": [
                        {"itemId": i, "type": "hotel", "serviceType": "ONLINE", "state": self.item_status}
                        for i in self.items
                    ]
                    if self.order_has_items
                    else [],
                }
            elif url.path.endswith("/order/gateway/orders") and request.method == "GET":
                assert "clientOrderId" in parse_qs(url.query)
                response = [{"orderId": 4321}]
            elif url.path.endswith("/cancel"):
                assert request.method == "POST" and body == {}
                response = self.booking_item(url.path.split("/")[-2], self.cancel_status)
                self.item_status = self.cancel_status
            elif "/hotel/gateway/booking_items/" in url.path:
                response = self.booking_item(url.path.rsplit("/", 1)[1])
            else:
                raise AssertionError(f"Undocumented request: {request.method} {url.path}")
        return Response(response)

    def booking_item(self, item_id, status=None):
        return {
            "itemId": item_id,
            "orderId": 4321,
            "status": status or self.item_status,
            "isCancellationAllowed": True,
            "providerData": {"providerReferenceId": "HB-FIXTURE-REF"},
            "createdAt": "2026-10-21T12:00:00+00:00",
            "updatedAt": "2026-10-21T12:30:00+00:00",
            "price": self.current["price"],
            "finePolicies": deepcopy(self.current.get("finePolicies")),
        }

    @staticmethod
    def raise_error(request, status, code):
        raise HTTPError(
            request.full_url,
            status,
            "fixture",
            {},
            io.BytesIO(
                json.dumps(
                    {
                        "title": "Error",
                        "description": "Do not expose secrets",
                        "details": {"errorCode": code, "errorId": "fixture-id"},
                    }
                ).encode()
            ),
        )


class Response:
    status = 201

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return json.dumps(self.payload).encode()


@pytest.fixture
def gateway(monkeypatch):
    cache.clear()
    gateway = Gateway()
    monkeypatch.setattr("integrations.hotelbook.build_opener", lambda *args: gateway)
    monkeypatch.setattr(HotelbookAdapter, "poll_interval", 0)
    return gateway


@pytest.fixture
def hb_supplier(tenant):
    supplier = Supplier.objects.create(tenant=tenant, name="Hotelbook", service_kinds=["hotel"])
    SupplierCredential.objects.create(
        tenant=tenant,
        supplier=supplier,
        provider_adapter="hotelbook",
        status="active",
        encrypted_secrets=json.dumps(
            {"login": "fixture-login", "password": "fixture-password", "default_citizenship": "KG"}
        ),
    )
    return supplier


def context(tenant, supplier):
    return AdapterContext(tenant_id=tenant.id, supplier_id=supplier.id)


def criteria(hotel_id=1251539):
    return {
        "location": str(hotel_id),
        "check_in": "2027-03-10",
        "check_out": "2027-03-12",
        "guests": 1,
        "rooms": 1,
    }


def jobs():
    call_command("run_jobs", "--once", "--worker-id", "hotelbook-test")


def post(client, path, body=None, key=None):
    extra = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
    response = client.post("/api/v1/" + path, body or {}, format="json", **extra)
    assert response.status_code in (200, 201, 202), response.content
    return response.json()


def ready_booking(
    admin_client,
    tenant,
    hb_supplier,
    hotel_id=1251539,
    *,
    revalidate_offer=True,
    preflight=True,
    stay_times=None,
    booking_options=None,
):
    person = Person.objects.create(
        tenant=tenant,
        surname="Иванов",
        given_name="Пётр",
        latin_surname="IVANOV",
        latin_given_name="PETR",
        birth_date="1990-01-01",
        gender="male",
        citizenship="KG",
    )
    PersonDocument.objects.create(
        tenant=tenant, person=person, type="foreign_passport", number="fixture-doc", expires_at="2033-01-01"
    )
    order = post(
        admin_client,
        "orders/",
        {
            "client_person": str(person.id),
            "planned_start": "2027-03-10",
            "planned_end": "2027-03-12",
            "participants": [{"person": str(person.id)}],
        },
    )
    search = post(
        admin_client,
        "service-searches/",
        {"kind": "hotel", "criteria": {**criteria(hotel_id), **(stay_times or {})}},
    )
    jobs()
    offers = admin_client.get(f"/api/v1/service-searches/{search['search_id']}/offers/").json()
    assert offers["count"] == 1
    picked = offers["results"][0]
    assert picked["itinerary"]["property_name"] == TEST_HOTELS[hotel_id]
    assert picked["itinerary"]["room"] == "Standard Double"
    assert picked["fare"]["cancellation_rules"]
    assert "hotelbook" not in picked and "raw_snapshot" not in picked
    if revalidate_offer:
        post(admin_client, f"service-offers/{picked['id']}/revalidate/")
    service = post(admin_client, f"orders/{order['id']}/services/", {"offer_id": picked["id"], **(booking_options or {})})
    workflow = post(admin_client, "booking-workflows/", {"order": order["id"], "services": [service["id"]]})
    if preflight:
        result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
        assert result["ok"] and not result["price_changes"]
    return workflow, service


def start(admin_client, workflow):
    post(admin_client, f"booking-workflows/{workflow['id']}/start/", key="start-hb")
    jobs()
    return admin_client.get(f"/api/v1/booking-workflows/{workflow['id']}/status/").json()


@pytest.mark.parametrize("hotel_id", list(TEST_HOTELS))
def test_full_crm_flow(admin_client, tenant, hb_supplier, gateway, hotel_id):
    gateway.current = offer(hotel_id)
    workflow, service = ready_booking(admin_client, tenant, hb_supplier, hotel_id)
    result = start(admin_client, workflow)
    assert result["status"] == "completed"
    item = result["items"][0]
    assert item["status"] == "booked" and len(item["locator"]) == 32
    adapter = get_adapter("hotelbook")
    assert adapter.retrieve_booking(context(tenant, hb_supplier), item["locator"])["status"] == "booked"
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    post(admin_client, f"booking-workflows/{workflow['id']}/cancel/", key="cancel-hb")
    jobs()
    stored = OrderService.objects.get(pk=service["id"])
    assert stored.status == "cancelled"
    assert stored.provider_snapshot["hotelbook_booking"]["items"][0]["itemId"] == ITEM_ID
    assert stored.supplier_cost == Decimal("120.25")
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    stored.refresh_from_db()
    assert stored.status == "cancelled"
    cancelled_state = admin_client.get(f"/api/v1/booking-workflows/{workflow['id']}/status/").json()
    assert cancelled_state["status"] == "cancelled"
    assert cancelled_state["items"][0]["status"] == "compensated"
    assert stored.provider_snapshot["hotelbook_booking"]["items"][0]["status"] == "CANCELED"
    paths = [r[1] for r in gateway.calls]
    assert paths.count("/api/v1/ru/hotel/gateway/book") == 1
    assert paths.count("/api/v1/ru/gateway/login") == 1
    logs = json.dumps(list(IntegrationLog.objects.values("request_sanitized", "response_sanitized")))
    assert "fixture-password" not in logs and "fixture-login" not in logs and "fixture-jwt" not in logs


@pytest.mark.parametrize("hotel_id", list(TEST_HOTELS)[1:])
def test_remaining_test_hotels(tenant, hb_supplier, gateway, hotel_id):
    gateway.current = offer(hotel_id)
    adapter = get_adapter("hotelbook")
    offers = adapter.search(context(tenant, hb_supplier), "hotel", criteria(hotel_id))
    assert offers[0]["itinerary"]["property_name"] == TEST_HOTELS[hotel_id]
    assert offers[0]["hotelbook"]["hotel_id"] == hotel_id
    assert adapter.revalidate(context(tenant, hb_supplier), offers[0])["status"] == "valid"
    assert adapter.fare_rules(context(tenant, hb_supplier), offers[0])["cancel"]


def test_search_drains_finished_pages(tenant, hb_supplier, gateway):
    adapter = HotelbookAdapter()
    adapter.page_size = 1
    second = offer()
    second["offerId"] = "second-rate"
    gateway.pages = [
        {"finished": False, "totalOffers": 0, "searchOffers": []},
        {"finished": True, "totalOffers": 2, "searchOffers": [offer()]},
        {"finished": True, "totalOffers": 2, "searchOffers": [second]},
    ]
    offers = adapter.search(context(tenant, hb_supplier), "hotel", criteria())
    assert len(offers) == 2
    assert [c[2]["offset"] for c in gateway.calls if "/results/" in c[1]] == [["0"], ["0"], ["1"]]


@pytest.mark.parametrize(
    "code,status,expected",
    [
        ("ERR013#1", 401, "AUTH_ERROR"),
        ("ERR013#5", 403, "AUTH_ERROR"),
        ("ERR018#1", 400, "AVAILABILITY_CONFLICT"),
        ("ERR003#5", 500, "AVAILABILITY_CONFLICT"),
        ("ERR006#2", 400, "PRICE_CHANGED"),
        ("ERR006#9", 400, "RATE_CHANGED"),
        ("ERRH003#1", 400, "RATE_UNAVAILABLE"),
        ("ERR004#1", 400, "INVALID_REQUEST"),
    ],
)
def test_provider_errors_normalized(tenant, hb_supplier, gateway, code, status, expected):
    gateway.failure = ("/search/details", (status, code))
    adapter = get_adapter("hotelbook")
    snapshot = adapter.search(context(tenant, hb_supplier), "hotel", criteria())[0]
    with pytest.raises(AdapterError) as exc:
        adapter.revalidate(context(tenant, hb_supplier), snapshot)
    assert exc.value.code == expected
    assert "Do not expose" not in str(exc.value)


def test_rejected_token_refreshes_once(tenant, hb_supplier, gateway):
    gateway.fail_once_auth = True
    get_adapter("hotelbook").search(context(tenant, hb_supplier), "hotel", criteria())
    assert sum(c[1].endswith("/gateway/login") for c in gateway.calls) == 2


def test_preflight_uses_real_adapter_and_blocks_unavailable(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/search/details", (400, "ERR018#1"))
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert not result["ok"] and result["blocking_errors"][0]["code"] == "AVAILABILITY_CONFLICT"


def test_price_change_persisted_and_confirmed_with_markup(admin_client, tenant, hb_supplier, gateway):
    SupplierMarkupRule.objects.create(
        tenant=tenant, supplier=hb_supplier, service_kind="hotel", amount_type="percent", amount_value=10
    )
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.current["price"]["amount"] = 150.00
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert result["price_changes"][0]["new"] == "165.00"
    stored = OrderService.objects.get(pk=service["id"])
    assert stored.supplier_cost == Decimal("150")
    response = admin_client.post(
        f"/api/v1/booking-workflows/{workflow['id']}/start/",
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="no-confirm",
    )
    assert response.status_code == 409
    post(admin_client, f"booking-workflows/{workflow['id']}/start/", {"confirm": True}, key="confirmed")
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "booked"


def test_offer_revalidate_updates_attach_snapshot(admin_client, tenant, hb_supplier, gateway):
    search = post(admin_client, "service-searches/", {"kind": "hotel", "criteria": criteria()})
    jobs()
    picked = ServiceOffer.objects.get(session_id=search["search_id"])
    gateway.current["price"]["amount"] = 175.50
    result = post(admin_client, f"service-offers/{picked.id}/revalidate/")
    assert result["revalidation"]["status"] == "price_changed"
    picked.refresh_from_db()
    assert picked.price_amount == Decimal("175.50") and picked.raw_snapshot["price"]["amount"] == "175.5"


def test_pending_confirmation_does_not_mark_booked(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.item_status = "CONFIRM_IN_PROGRESS"
    result = start(admin_client, workflow)
    item = result["items"][0]
    assert item["status"] == "unknown" and OrderService.objects.get(pk=service["id"]).status == "approval"
    gateway.item_status = "CONFIRMED"
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "booked"


def test_booking_timeout_requires_inquiry_and_never_rebooks(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/hotel/gateway/book", TimeoutError())
    item = start(admin_client, workflow)["items"][0]
    assert item["status"] == "unknown" and item["error_code"] == "BOOKING_UNKNOWN"
    gateway.failure = None
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "booked"
    assert sum(c[1].endswith("/hotel/gateway/book") for c in gateway.calls) == 1


def test_multi_item_cancel_and_pending_confirmation(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.items.append("0a04ef24-24a4-4000-8000-000000000002")
    item = start(admin_client, workflow)["items"][0]
    gateway.cancel_status = "CONFIRM_IN_PROGRESS"
    post(admin_client, f"booking-workflows/{workflow['id']}/cancel/", key="pending-cancel")
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "booked"
    gateway.item_status = "CANCELED"
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "cancelled"
    assert sum(c[1].endswith("/cancel") for c in gateway.calls) == 2


def test_credentials_tenant_isolation(tenant, other_tenant, hb_supplier, gateway):
    with pytest.raises(AdapterError, match="Нет активных"):
        get_adapter("hotelbook").search(context(other_tenant, hb_supplier), "hotel", criteria())
    assert not gateway.calls


def test_test_hotel_restriction(tenant, hb_supplier, gateway):
    with pytest.raises(AdapterError) as exc:
        get_adapter("hotelbook").search(
            context(tenant, hb_supplier), "hotel", {**criteria(), "hotelbook": {"hotels": [9999]}}
        )
    assert exc.value.code == "TEST_HOTEL_REQUIRED"
    assert not gateway.calls


def test_no_credentials_never_falls_back_to_mock(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    SupplierCredential.objects.filter(supplier=hb_supplier).update(status="failed")
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert not result["ok"] and result["blocking_errors"][0]["code"] == "PROVIDER_NOT_CONFIGURED"
    assert BookingWorkflowItem.objects.get(workflow_id=workflow["id"]).status == "pending"


def test_failed_second_preflight_revokes_start(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/search/details", TimeoutError())
    assert not post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")["ok"]
    response = admin_client.post(
        f"/api/v1/booking-workflows/{workflow['id']}/start/",
        {"confirm": True},
        format="json",
        HTTP_IDEMPOTENCY_KEY="revoked",
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "PREFLIGHT_REQUIRED"


def test_tariff_changes_need_confirmation(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    gateway.current["finePolicies"]["cancel"][0]["from"] = None
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert result["warnings"][0]["code"] == "RATE_CHANGED"
    response = admin_client.post(
        f"/api/v1/booking-workflows/{workflow['id']}/start/", {}, format="json", HTTP_IDEMPOTENCY_KEY="terms"
    )
    assert response.status_code == 409


def test_book_price_race_is_not_sent(admin_client, tenant, hb_supplier, gateway, monkeypatch):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.current["price"]["amount"] = 999
    result = start(admin_client, workflow)
    assert result["items"][0]["error_code"] == "PRICE_CHANGED"
    assert not any(c[1].endswith("/hotel/gateway/book") for c in gateway.calls)
    assert OrderService.objects.get(pk=service["id"]).status == "proposed"


def test_guest_count_mismatch_is_not_sent(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    post(admin_client, f"booking-workflows/{workflow['id']}/start/", key="before-guest-removal")
    OrderService.objects.get(pk=service["id"]).passengers.update(status="cancelled")
    jobs()
    assert OrderService.objects.get(pk=service["id"]).workflow_items.get().error_code == "PREFLIGHT_REQUIRED"
    assert not any(c[1].endswith("/hotel/gateway/book") for c in gateway.calls)


def test_no_duplicate_booking_of_concrete_offer(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    assert start(admin_client, workflow)["items"][0]["status"] == "booked"
    # A second CRM service referencing the same search offer is not a new hotel room.
    picked = ServiceOffer.objects.first()
    order = post(
        admin_client,
        "orders/",
        {
            "client_person": str(Person.objects.first().id),
            "participants": [{"person": str(Person.objects.first().id)}],
        },
    )
    service = post(admin_client, f"orders/{order['id']}/services/", {"offer_id": str(picked.id)})
    duplicate = post(admin_client, "booking-workflows/", {"order": order["id"], "services": [service["id"]]})
    assert post(admin_client, f"booking-workflows/{duplicate['id']}/preflight/")["ok"]
    post(admin_client, f"booking-workflows/{duplicate['id']}/start/", key="duplicate-start")
    jobs()
    item = BookingWorkflowItem.objects.get(workflow_id=duplicate["id"])
    assert item.error_code == "DUPLICATE_BOOKING"
    assert sum(c[1].endswith("/hotel/gateway/book") for c in gateway.calls) == 1


def test_service_cancel_runs_provider_workflow(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    start(admin_client, workflow)
    stored = OrderService.objects.get(pk=service["id"])
    post(admin_client, f"services/{stored.id}/cancel/", {"version": stored.version})
    jobs()
    stored.refresh_from_db()
    assert stored.status == "cancelled"
    assert any(c[1].endswith("/cancel") for c in gateway.calls)


def test_service_cannot_fake_a_provider_booking(admin_client, tenant, hb_supplier, gateway):
    _, service = ready_booking(admin_client, tenant, hb_supplier)
    stored = OrderService.objects.get(pk=service["id"])
    response = admin_client.post(
        f"/api/v1/services/{stored.id}/book/", {"version": stored.version}, format="json"
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "BOOKING_WORKFLOW_REQUIRED"


def test_booking_failure_normalized(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/hotel/gateway/book", (400, "ERR004#1"))
    assert start(admin_client, workflow)["items"][0]["error_code"] == "BOOKING_REJECTED"


def test_order_creation_timeout_recovers_by_client_reference(admin_client, tenant, hb_supplier, gateway):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/order/gateway/orders", TimeoutError())
    item = start(admin_client, workflow)["items"][0]
    assert item["status"] == "unknown"
    gateway.failure = None
    gateway.order_has_items = False
    post(admin_client, f"booking-workflows/{workflow['id']}/status-inquiry/", {"item": item["id"]})
    jobs()
    assert OrderService.objects.get(pk=service["id"]).status == "proposed"
    assert BookingWorkflowItem.objects.get(pk=item["id"]).status == "unknown"
    assert sum(c[1].endswith("/order/gateway/orders") and c[0] == "POST" for c in gateway.calls) == 1


def test_connection_check_authenticates(tenant, hb_supplier, gateway):
    from suppliers.job_handlers import verify_supplier_credentials

    assert verify_supplier_credentials(hb_supplier)["status"] == "connected"
    assert any(c[1].endswith("/gateway/login") for c in gateway.calls)


def test_invalid_login_does_not_report_connected(tenant, hb_supplier, gateway, monkeypatch):
    from suppliers.job_handlers import verify_supplier_credentials

    def reject(request, timeout):
        Gateway.raise_error(request, 401, "ERR013#1")

    monkeypatch.setattr(gateway, "open", reject)
    assert verify_supplier_credentials(hb_supplier)["status"] == "failed"
    assert SupplierCredential.objects.get(supplier=hb_supplier).status == "failed"


def test_raw_credentials_are_encrypted_in_database(tenant, hb_supplier):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT encrypted_secrets FROM suppliers_credential WHERE supplier_id = %s", [hb_supplier.id]
        )
        stored = cursor.fetchone()[0]
    assert stored.startswith("enc$1$") and "fixture-password" not in stored


def test_expired_offer_requires_new_search(tenant, hb_supplier, gateway):
    adapter = get_adapter("hotelbook")
    picked = adapter.search(context(tenant, hb_supplier), "hotel", criteria())[0]
    picked["expires_at"] = "2020-01-01T00:00:00Z"
    with pytest.raises(AdapterError) as exc:
        adapter.revalidate(context(tenant, hb_supplier), picked)
    assert exc.value.code == "OFFER_EXPIRED"


def test_pending_cancel_does_not_repeat_mutation(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    item = start(admin_client, workflow)["items"][0]
    gateway.cancel_status = "CONFIRM_IN_PROGRESS"
    adapter = get_adapter("hotelbook")
    ctx = context(tenant, hb_supplier)
    with pytest.raises(AdapterError, match="ожидается подтверждение"):
        adapter.cancel(ctx, item["locator"])
    with pytest.raises(AdapterError):
        adapter.cancel(ctx, item["locator"])
    assert sum(c[1].endswith("/cancel") for c in gateway.calls) == 1


def test_required_end_customer_comes_from_crm_order(admin_client, tenant, hb_supplier, gateway):
    gateway.current["isEndCustomerNeeded"] = True
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    assert start(admin_client, workflow)["items"][0]["status"] == "booked"
    assert (
        next(c[3] for c in gateway.calls if c[1].endswith("/order/gateway/orders") and c[0] == "POST")[
            "customer"
        ]["type"]
        == "PRIVATE"
    )


def test_missing_hotel_search_fails_without_offers_or_booking(admin_client, tenant, hb_supplier, gateway):
    # A missing/deleted hotel must fail safely even if its ID is sandbox-allowlisted.
    gateway.failure = ("/hotel/gateway/search", (400, "ERR001#4"))
    search = post(admin_client, "service-searches/", {"kind": "hotel", "criteria": criteria(131687)})
    jobs()
    status = admin_client.get(f"/api/v1/service-searches/{search['search_id']}/").json()
    assert status["status"] == "failed"
    run = status["provider_runs"][0]
    assert run["provider_adapter"] == "hotelbook"
    assert run["error_code"] == "SEARCH_CRITERIA_INVALID"
    assert not ServiceOffer.objects.filter(session_id=search["search_id"]).exists()
    assert not OrderService.objects.exists()
    assert not BookingWorkflowItem.objects.exists()
    assert not any(c[1].endswith(("/order/gateway/orders", "/hotel/gateway/book")) for c in gateway.calls)
    error = get_adapter("hotelbook")._error(400, {"details": {"errorCode": "ERR001#4"}}, "search")
    assert error.category == "validation" and not error.retry_safe
    assert "не найдены" in str(error)


def test_inactive_hotelbook_credentials_never_search_mock(admin_client, tenant, hb_supplier, gateway):
    SupplierCredential.objects.filter(supplier=hb_supplier).update(status="failed")
    search = post(admin_client, "service-searches/", {"kind": "hotel", "criteria": criteria()})
    jobs()
    status = admin_client.get(f"/api/v1/service-searches/{search['search_id']}/").json()
    assert status["status"] == "failed"
    assert status["provider_runs"][0]["provider_adapter"] == "hotelbook"
    assert status["provider_runs"][0]["error_code"] == "PROVIDER_NOT_CONFIGURED"
    assert ServiceOffer.objects.filter(session_id=search["search_id"]).count() == 0
    assert not gateway.calls


def test_unknown_booking_blocks_local_order_cancellation(
    admin_client, admin_user, tenant, hb_supplier, gateway
):
    from common.errors import ApiError
    from common.models import BackgroundJob
    from orders.job_handlers import cancel_order_job

    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.failure = ("/hotel/gateway/book", TimeoutError())
    assert start(admin_client, workflow)["items"][0]["status"] == "unknown"
    order = OrderService.objects.get(pk=service["id"]).order
    job = BackgroundJob.objects.create(
        tenant=tenant,
        kind="orders.cancel",
        payload={"order_id": str(order.id), "user_id": str(admin_user.id)},
    )
    with pytest.raises(ApiError) as exc:
        cancel_order_job(job)
    assert exc.value.code == "PROVIDER_CANCEL_REQUIRED"
    order.refresh_from_db()
    assert order.status != "cancelled"


def test_private_customer_omits_legal_company_fields():
    from types import SimpleNamespace

    from booking.job_handlers import _booking_customer

    person = SimpleNamespace(full_name="LOCAL HOTELBOOKTEST")
    assert _booking_customer(SimpleNamespace(client_person=person, client_company=None)) == {
        "type": "PRIVATE"
    }
    company = SimpleNamespace(legal_name="Test Company", tax_id="1234567890", legal_address="Test address")
    assert _booking_customer(SimpleNamespace(client_person=None, client_company=company)) == {
        "type": "LEGAL",
        "name": "Test Company",
        "inn": "1234567890",
        "address": "Test address",
    }


def test_sandbox_hotel_autocomplete_is_supplier_scoped(admin_client, tenant, hb_supplier, other_tenant):
    response = admin_client.get("/api/v1/service-searches/hotel-locations/?q=Первомайская")
    assert response.status_code == 200
    data = response.json()
    assert data["provider_specific"]
    assert len(data["results"]) == 1
    assert data["results"][0]["value"] == TEST_HOTELS[131687]
    assert data["results"][0]["source"] == "hotelbook"
    by_id = admin_client.get("/api/v1/service-searches/hotel-locations/?q=131687").json()
    assert by_id["results"] == data["results"]
    assert admin_client.get("/api/v1/service-searches/hotel-locations/?q=31687").json()["results"] == []
    SupplierCredential.objects.filter(supplier=hb_supplier).update(environment="production")
    assert not admin_client.get("/api/v1/service-searches/hotel-locations/?q=131687").json()[
        "provider_specific"
    ]
    SupplierCredential.objects.filter(supplier=hb_supplier).update(environment="sandbox", tenant=other_tenant)
    # Mismatched credential ownership must never expose supplier options.
    assert not admin_client.get("/api/v1/service-searches/hotel-locations/?q=131687").json()[
        "provider_specific"
    ]


@pytest.mark.parametrize("location", ["Первомайская", "мастер отель", "Мастер-Отель Первомайская"])
def test_sandbox_search_accepts_partial_hotel_names(tenant, hb_supplier, gateway, location):
    adapter = get_adapter("hotelbook")
    credential, config = adapter._config(context(tenant, hb_supplier))
    request = adapter._search_payload(
        context(tenant, hb_supplier), credential, config, {**criteria(131687), "location": location}
    )
    assert request["hotels"] == [131687]


def test_normal_search_pages_until_finished_and_drained(tenant, hb_supplier, gateway):
    second = {**offer(), "offerId": "second"}
    gateway.pages = [
        {"finished": False, "totalOffers": 1, "searchOffers": [offer()]},
        {"finished": False, "totalOffers": 1, "searchOffers": []},
        {"finished": True, "totalOffers": 2, "searchOffers": [second]},
    ]
    assert len(HotelbookAdapter().search(context(tenant, hb_supplier), "hotel", criteria())) == 2
    calls = [c for c in gateway.calls if "/results/" in c[1]]
    assert [c[2]["offset"] for c in calls] == [["0"], ["1"], ["1"]]
    assert all(c[2]["limit"] == ["5000"] for c in calls)


def test_worker_always_requests_fresh_details_without_dictionary_lookup(
    admin_client, tenant, hb_supplier, gateway
):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    gateway.calls.clear()
    # Even eviction of dictionary caches must not cause lookups for known guests/hotel.
    cache.clear()
    assert start(admin_client, workflow)["items"][0]["status"] == "booked"
    paths = [c[1] for c in gateway.calls]
    assert not any("/dict/" in path for path in paths)
    assert paths.count("/api/v1/ru/hotel/gateway/search/details") == 1
    assert paths.index("/api/v1/ru/hotel/gateway/search/details") < paths.index(
        "/api/v1/ru/order/gateway/orders"
    )
    adapter = HotelbookAdapter()
    stored = OrderService.objects.get(pk=service["id"])
    gateway.calls.clear()
    adapter.retrieve_booking(context(tenant, hb_supplier), stored.external_id)
    assert [c[1] for c in gateway.calls] == [f"/api/v1/ru/hotel/gateway/booking_items/{ITEM_ID}"]


@pytest.mark.parametrize("change", ["price", "terms", "expired", "tampered"])
def test_worker_revalidates_untrusted_or_stale_snapshot(
    admin_client, tenant, hb_supplier, gateway, monkeypatch, change
):
    workflow, service = ready_booking(admin_client, tenant, hb_supplier)
    post(admin_client, f"booking-workflows/{workflow['id']}/start/", key="before-worker-change")
    stored = OrderService.objects.get(pk=service["id"])
    if change == "expired":
        stored.provider_snapshot["expires_at"] = "2020-01-01T00:00:00Z"
    elif change == "tampered":
        stored.provider_snapshot["hotelbook"]["offer"]["confirmationMode"] = "ON_REQUEST"
    else:
        if change == "price":
            gateway.current["price"]["amount"] = 999
        else:
            gateway.current["finePolicies"]["cancel"][0]["from"] = None
    stored.save()
    gateway.calls.clear()
    jobs()
    result = admin_client.get(f"/api/v1/booking-workflows/{workflow['id']}/status/").json()
    assert result["items"][0]["error_code"] in ("PRICE_CHANGED", "RATE_CHANGED", "PREFLIGHT_REQUIRED")
    assert not any(c[1].endswith("/hotel/gateway/book") for c in gateway.calls)


def test_token_is_shared_between_database_cache_instances(tenant, hb_supplier, gateway, settings):
    from django.core.cache.backends.db import DatabaseCache

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "crm_shared_cache",
        }
    }
    adapter = HotelbookAdapter()
    ctx = context(tenant, hb_supplier)
    credential, config = adapter._config(ctx)
    key = adapter._cache_key(credential, config, "token")
    assert adapter._token(ctx, credential, config) == "fixture-jwt"
    independent_cache = DatabaseCache("crm_shared_cache", {})
    assert independent_cache.get(key) == cache.get(key)
    assert "fixture-jwt" not in independent_cache.get(key)
    assert HotelbookAdapter()._token(ctx, credential, config) == "fixture-jwt"
    assert sum(c[1].endswith("/gateway/login") for c in gateway.calls) == 1
    gateway.fail_once_auth = True
    adapter._request(ctx, "hotel_details", "GET", "/api/v1/ru/dict/gateway/hotel/hotels/1251539")
    assert sum(c[1].endswith("/gateway/login") for c in gateway.calls) == 2
    independent_cache.clear()


@pytest.mark.parametrize("known", [True, False])
def test_guest_citizenship_resolved_once_per_code(tenant, hb_supplier, gateway, monkeypatch, known):
    adapter = HotelbookAdapter()
    ctx = context(tenant, hb_supplier)
    snapshot = adapter.search(ctx, "hotel", criteria())[0]
    snapshot["hotelbook"]["offer"]["rooms"][0]["adults"] = 2
    if not known:
        snapshot["hotelbook"].pop("citizenship_ids")
    lookups = []

    def country(*args):
        lookups.append(args[-1])
        return 77

    monkeypatch.setattr(adapter, "_country_id", country)
    _, config = adapter._config(ctx)
    passenger = {
        "birth_date": "1990-01-01",
        "gender": "male",
        "latin_given_name": "TEST",
        "latin_surname": "GUEST",
        "citizenship": "KG",
    }
    rooms = adapter._guests(ctx, config, snapshot, [passenger, passenger])
    assert len(rooms[0]["guests"]) == 2
    assert lookups == ([] if known else ["KG"])


def test_login_failure_keeps_sanitized_integration_log(tenant, hb_supplier, gateway, monkeypatch):
    def reject(request, timeout):
        Gateway.raise_error(request, 401, "ERR013#1")

    monkeypatch.setattr(gateway, "open", reject)
    with pytest.raises(AdapterError):
        HotelbookAdapter().search(context(tenant, hb_supplier), "hotel", criteria())
    log = IntegrationLog.objects.get(operation="login")
    assert log.result == "error" and log.error_code == "AUTH_ERROR"
    assert "fixture-password" not in json.dumps(log.request_sanitized)


@pytest.mark.parametrize("policy_key", ["finePolicies", "fines"])
@pytest.mark.parametrize(
    "change",
    [None, "cancel_amount", "change_amount", "currency", "date", "condition", "info", "no_show"],
)
def test_revalidation_compares_fine_semantics(tenant, hb_supplier, gateway, policy_key, change):
    adapter = HotelbookAdapter()
    ctx = context(tenant, hb_supplier)
    search_offer = offer()
    search_offer["finePolicies"]["change"] = deepcopy(search_offer["finePolicies"]["cancel"])
    for kind in ("cancel", "change"):
        search_offer["finePolicies"][kind][0]["condition"] = "Before check-in"
    policies = search_offer.pop("finePolicies")
    search_offer[policy_key] = policies
    gateway.current = deepcopy(search_offer)
    snapshot = adapter.search(ctx, "hotel", criteria())[0]
    gateway.current = enriched_details(gateway.current)
    snapshot = adapter.revalidate(ctx, snapshot)["snapshot"]
    original_snapshot = deepcopy(snapshot)
    details_policies = gateway.current[policy_key]
    for kind in ("cancel", "change"):
        fine = details_policies[kind][0]
        fine["amount"] = fine.pop("price", fine.get("amount"))
        fine["amount"]["amount"] = format(Decimal(str(fine["amount"]["amount"])), ".3f")
    if change == "cancel_amount":
        details_policies["cancel"][0]["amount"]["amount"] = "121.25"
    elif change == "change_amount":
        details_policies["change"][0]["amount"]["amount"] = "121.25"
    elif change == "currency":
        details_policies["cancel"][0]["amount"]["currency"] = "USD"
    elif change == "date":
        details_policies["cancel"][0]["from"] = "2027-03-09T12:00:00+01:00"
    elif change == "condition":
        details_policies["change"][0]["condition"] = "Any time"
    elif change == "info":
        details_policies["info"] = ["New cancellation condition"]
    elif change == "no_show":
        details_policies["noShow"]["amount"] = "150.00"
    result = adapter.revalidate(ctx, snapshot)
    assert result["terms_changed"] is (change is not None)
    assert result["status"] == "valid"  # The room price did not change.
    assert snapshot == original_snapshot
    rules = result["fare_rules"]
    assert "amount" not in rules["cancel"][0]
    assert rules["cancel"][0]["price"]["amount"]
    assert not any(c[1].endswith(("/hotel/gateway/book", "/cancel")) for c in gateway.calls)


def test_preflight_accepts_equivalent_details_fine_schema(admin_client, tenant, hb_supplier, gateway):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    fine = gateway.current["finePolicies"]["cancel"][0]
    fine["amount"] = fine.pop("price")
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert result["ok"] and not result["price_changes"]
    assert not any(warning["code"] == "RATE_CHANGED" for warning in result["warnings"])
    assert not any(c[1].endswith(("/hotel/gateway/book", "/cancel")) for c in gateway.calls)


def enriched_details(search_offer):
    details = deepcopy(search_offer)
    policies = details.get("finePolicies") or details["fines"]
    policies["cancel"].append({"from": None, "amount": {"amount": "0", "currency": "EUR"}})
    policies["change"] = [{"from": None, "amount": {"amount": "50", "currency": "EUR"}}]
    policies["info"] = ["Full cancellation conditions"]
    policies["noShow"] = {"amount": "6056", "currency": "EUR", "info": "Full no-show conditions"}
    return details


def test_first_preflight_enriches_and_persists_detailed_baseline(
    admin_client, tenant, hb_supplier, gateway, monkeypatch
):
    gateway.current["price"]["amount"] = 6056
    workflow, service_data = ready_booking(
        admin_client, tenant, hb_supplier, revalidate_offer=False, preflight=False
    )
    service = OrderService.objects.get(pk=service_data["id"])
    assert "hotelbook_revalidation" not in service.provider_snapshot
    gateway.current = enriched_details(gateway.current)
    result = post(admin_client, f"booking-workflows/{workflow['id']}/preflight/")
    assert result["ok"] and not result["price_changes"]
    assert any(w["code"] == "RATE_CHANGED" for w in result["warnings"])
    service.refresh_from_db()
    snapshot = service.provider_snapshot
    assert snapshot["hotelbook"]["terms_source"] == "details"
    assert snapshot["hotelbook"]["revalidated_at"]
    assert snapshot["hotelbook_revalidation"]
    assert len(snapshot["hotelbook"]["offer"]["finePolicies"]["cancel"]) == 2
    expected_policies = json.loads(json.dumps(gateway.current["finePolicies"]), parse_float=str)
    assert snapshot["hotelbook"]["offer"]["finePolicies"] == expected_policies
    assert snapshot["hotelbook"]["search_id"] == SEARCH_ID
    assert snapshot["hotelbook"]["hotel"]["id"] == gateway.current["hotelId"]
    gateway.calls.clear()
    post(
        admin_client, f"booking-workflows/{workflow['id']}/start/", {"confirm": True}, key="details-approved"
    )
    jobs()
    assert any(c[1].endswith("/search/details") for c in gateway.calls)
    # Every booking validation requests details, preserving its authoritative baseline.
    adapter = HotelbookAdapter()
    assert adapter._booking_validation(context(tenant, hb_supplier), snapshot)["terms_changed"] is False


@pytest.mark.parametrize("details_price,expected", [(6056, "valid"), (6057, "price_changed")])
def test_first_details_compares_search_price(tenant, hb_supplier, gateway, details_price, expected):
    gateway.current["price"]["amount"] = 6056
    adapter = HotelbookAdapter()
    ctx = context(tenant, hb_supplier)
    search = adapter.search(ctx, "hotel", criteria())[0]
    gateway.current = enriched_details(gateway.current)
    gateway.current["price"]["amount"] = details_price
    result = adapter.revalidate(ctx, search)
    assert result["status"] == expected
    assert result["terms_changed"] is True
    assert result["snapshot"]["hotelbook"]["terms_source"] == "details"


@pytest.mark.parametrize("detailed", [False, True])
@pytest.mark.parametrize("change", ["confirmation", "rooms", "offer_id", "search_id", "hotel_id", "dates"])
def test_revalidation_preserves_critical_offer_checks(tenant, hb_supplier, gateway, detailed, change):
    adapter = HotelbookAdapter()
    ctx = context(tenant, hb_supplier)
    snapshot = adapter.search(ctx, "hotel", criteria())[0]
    if detailed:
        snapshot = adapter.revalidate(ctx, snapshot)["snapshot"]
    if change == "confirmation":
        gateway.current["confirmationMode"] = "ON_REQUEST"
    elif change == "rooms":
        gateway.current["rooms"][0]["adults"] = 2
    elif change == "offer_id":
        gateway.current["offerId"] = "other-offer"
    elif change == "search_id":
        gateway.current["searchId"] = "other-search"
    elif change == "hotel_id":
        gateway.current["hotelId"] = 131687
    elif change == "dates":
        gateway.current["checkOut"] = "2027-03-13"
    if detailed and change in ("confirmation", "rooms"):
        assert adapter.revalidate(ctx, snapshot)["terms_changed"] is True
    else:
        with pytest.raises(AdapterError) as error:
            adapter.revalidate(ctx, snapshot)
        assert error.value.code in ("RATE_CHANGED", "RATE_UNAVAILABLE")
    assert not any(c[1].endswith(("/hotel/gateway/book", "/cancel")) for c in gateway.calls)


@pytest.mark.parametrize("failure", [TimeoutError(), "invalid_offer"])
def test_fresh_details_failure_after_preflight_never_creates_supplier_order(
    admin_client, tenant, hb_supplier, gateway, failure
):
    workflow, _ = ready_booking(admin_client, tenant, hb_supplier)
    gateway.calls.clear()
    if isinstance(failure, Exception):
        gateway.failure = ("/search/details", failure)
    else:
        gateway.current["offerId"] = "no-longer-the-selected-offer"
    result = start(admin_client, workflow)
    assert result["items"][0]["error_code"] in ("TIMEOUT", "RATE_UNAVAILABLE")
    assert not any(c[1].endswith(("/order/gateway/orders", "/hotel/gateway/book")) for c in gateway.calls)
    log = IntegrationLog.objects.filter(operation="revalidate", order_id=workflow["order"]).last()
    assert log and log.url.endswith("/hotel/gateway/search/details")
    assert log.supplier_id == hb_supplier.pk


@pytest.mark.parametrize("change", ["price", "policy", "missing_policy"])
def test_worker_saves_details_changes_and_requires_explicit_new_preflight_confirmation(
    admin_client, tenant, hb_supplier, gateway, change
):
    workflow, service_data = ready_booking(admin_client, tenant, hb_supplier)
    if change == "price":
        gateway.current["price"]["amount"] = 150
    elif change == "policy":
        gateway.current["finePolicies"]["info"] = ["New penalty conditions"]
    else:
        gateway.current.pop("finePolicies")
    gateway.calls.clear()
    result = start(admin_client, workflow)
    assert result["items"][0]["error_code"] == ("PRICE_CHANGED" if change == "price" else "RATE_CHANGED")
    assert not any(c[1].endswith(("/order/gateway/orders", "/hotel/gateway/book")) for c in gateway.calls)
    service = OrderService.objects.get(pk=service_data["id"])
    snapshot = service.provider_snapshot
    assert snapshot["hotelbook_pending_confirmation"]
    assert snapshot["hotelbook"]["terms_source"] == "details"
    if change == "price":
        assert service.supplier_cost == Decimal("150")
    elif change == "policy":
        assert "New penalty conditions" in service.cancellation_rules["cancellation_rules"]
    else:
        assert "finePolicies" not in snapshot["hotelbook"]["offer"]
        assert service.cancellation_rules["free_cancel_until"] is None
        assert service.cancellation_rules["cancel"] == []
        assert "не означает отсутствие штрафа" in service.cancellation_rules["cancellation_rules"]
    # Even a stable next details response must not erase an unacknowledged change.
    retry = post(
        admin_client, "booking-workflows/", {"order": workflow["order"], "services": [str(service.pk)]}
    )
    check = post(admin_client, f"booking-workflows/{retry['id']}/preflight/")
    assert check["ok"] and any(w["code"] == "HOTELBOOK_CONFIRMATION_REQUIRED" for w in check["warnings"])
    denied = admin_client.post(
        f"/api/v1/booking-workflows/{retry['id']}/start/",
        {},
        format="json",
        HTTP_IDEMPOTENCY_KEY="without-new-confirmation",
    )
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    post(
        admin_client,
        f"booking-workflows/{retry['id']}/start/",
        {"confirm": True},
        key="accept-new-conditions",
    )
    gateway.calls.clear()
    jobs()
    service.refresh_from_db()
    assert service.status == "booked"
    assert "hotelbook_pending_confirmation" not in service.provider_snapshot
    paths = [c[1] for c in gateway.calls]
    assert paths.index("/api/v1/ru/hotel/gateway/search/details") < paths.index(
        "/api/v1/ru/order/gateway/orders"
    )
    booking = service.provider_snapshot["hotelbook_booking"]
    create_request = next(c[3] for c in gateway.calls if c[1].endswith("/order/gateway/orders"))
    assert booking["client_request_id"] == create_request["clientOrderId"]
    assert booking["order_id"] == 4321 and booking["items"][0]["itemId"] == ITEM_ID


@pytest.mark.parametrize("after_start", [False, True])
@pytest.mark.parametrize("change", ["snapshot", "guest"])
def test_preflight_cannot_be_reused_after_hotelbook_booking_inputs_change(
    admin_client, tenant, hb_supplier, gateway, after_start, change
):
    workflow, service_data = ready_booking(admin_client, tenant, hb_supplier)
    if after_start:
        post(admin_client, f"booking-workflows/{workflow['id']}/start/", key="before-input-change")
    service = OrderService.objects.get(pk=service_data["id"])
    if change == "snapshot":
        service.provider_snapshot["special_requests"] = "A different request"
        service.save(update_fields=["provider_snapshot"])
    else:
        person = service.passengers.get().participant.person
        person.latin_given_name = "ANOTHER"
        person.save(update_fields=["latin_given_name"])
    gateway.calls.clear()
    if after_start:
        jobs()
        item = service.workflow_items.get()
        assert item.error_code == "PREFLIGHT_REQUIRED"
    else:
        response = admin_client.post(
            f"/api/v1/booking-workflows/{workflow['id']}/start/",
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY="stale-inputs",
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "PREFLIGHT_REQUIRED"
    assert not any(c[1].endswith(("/order/gateway/orders", "/hotel/gateway/book")) for c in gateway.calls)


def test_details_missing_policy_does_not_reuse_search_free_cancellation(tenant, hb_supplier, gateway):
    adapter, ctx = HotelbookAdapter(), context(tenant, hb_supplier)
    gateway.current["finePolicies"] = {"cancel": [{"price": {"amount": 0, "currency": "EUR"}}]}
    snapshot = adapter.search(ctx, "hotel", criteria())[0]
    gateway.current.pop("finePolicies")
    result = adapter.revalidate(ctx, snapshot)
    assert result["terms_changed"]
    assert result["fare_rules"]["cancel"] == []
    assert result["fare_rules"]["free_cancel_until"] is None
    assert "finePolicies" not in result["snapshot"]["hotelbook"]["offer"]


def test_incomplete_penalty_amount_cannot_imply_free_cancellation():
    value = offer()
    value["finePolicies"]["cancel"].insert(0, {"from": None, "price": {"currency": "EUR"}})
    rules = HotelbookAdapter()._rules(value)
    assert rules["free_cancel_until"] is None
    assert "amount" not in rules["cancel"][0]["price"]


@pytest.mark.parametrize("early,late", [("09:00", "18:00"), ("00:00", "23:30"), ("", "18:00"), ("09:30", "")])
def test_nonstandard_stay_times_survive_details_booking_summary_and_certificate(
    admin_client, tenant, hb_supplier, gateway, monkeypatch, early, late
):
    original = gateway.open

    def timed_details(request, timeout):
        if request.full_url.split("?")[0].endswith("/search/details"):
            gateway.current["price"]["amount"] = 150
        response = original(request, timeout)
        if "/dict/gateway/hotel/hotels/" in request.full_url:
            response.payload["details"].update(earliestCheckInTime="14:00", latestCheckOutTime="12:00")
        return response

    monkeypatch.setattr(gateway, "open", timed_details)
    workflow, service_data = ready_booking(
        admin_client,
        tenant,
        hb_supplier,
        stay_times={"early_arrival_time": early, "late_departure_time": late},
    )
    assert start(admin_client, workflow)["items"][0]["status"] == "booked"
    search_request = next(c[3] for c in gateway.calls if c[1].endswith("/hotel/gateway/search"))
    assert "earlyArrivalTime" not in search_request and "lateDepartureTime" not in search_request
    for call in gateway.calls:
        if call[1].endswith(("/search/details", "/hotel/gateway/book")):
            assert call[3].get("earlyArrivalTime") == (early or None)
            assert call[3].get("lateDepartureTime") == (late or None)
    service = OrderService.objects.get(pk=service_data["id"])
    assert service.supplier_cost == Decimal("150")
    itinerary = service.provider_snapshot["itinerary"]
    assert itinerary["check_in_time"] == (early or "14:00")
    assert itinerary["check_out_time"] == (late or "12:00")
    assert itinerary["standard_check_in_time"] == "14:00"
    assert itinerary["standard_check_out_time"] == "12:00"
    assert itinerary["stay_times_validated"] is True
    from documents.hotel_certificate import certificate_data
    from services.hotel_actions.presentation import booking_summary

    for data in (booking_summary(service), certificate_data(service)):
        assert data["check_in_time"] == (early or "14:00")
        assert data["check_out_time"] == (late or "12:00")


@pytest.mark.parametrize("value", ["24:00", "09:60", "9:00", "09:00:00", True, 9])
def test_invalid_stay_time_is_rejected_before_supplier_search(tenant, hb_supplier, gateway, value):
    with pytest.raises(AdapterError) as exc:
        HotelbookAdapter().search(
            context(tenant, hb_supplier), "hotel", {**criteria(), "early_arrival_time": value}
        )
    assert exc.value.code == "SEARCH_CRITERIA_INVALID"
    assert not any(c[1].endswith("/hotel/gateway/search") for c in gateway.calls)


def test_operator_request_survives_preflight_without_reaching_hotelbook_book(
    admin_client, tenant, hb_supplier, gateway
):
    remark = "Тихий номер на высоком этаже"
    gateway.current["isRemarkFreeFormAllowed"] = True
    workflow, service_data = ready_booking(
        admin_client, tenant, hb_supplier, booking_options={"hotel_operator_request": remark}
    )
    service = OrderService.objects.get(pk=service_data["id"])
    assert service.provider_snapshot["hotel_operator_request"] == remark
    assert start(admin_client, workflow)["items"][0]["status"] == "booked"
    payload = next(call[3] for call in gateway.calls if call[1].endswith("/hotel/gateway/book"))
    assert "freeRemark" not in payload
    assert "hotel_operator_request" not in payload
    assert remark not in str(payload)
    service.refresh_from_db()
    assert service.provider_snapshot["hotel_operator_request"] == remark
    log = IntegrationLog.objects.get(operation="book")
    assert remark not in str(log.request_sanitized)
    from services.hotel_actions.presentation import booking_summary

    assert booking_summary(service)["hotel_operator_request"] == remark


def test_missing_search_penalties_are_loaded_from_details_before_booking(tenant, hb_supplier, gateway):
    policies = gateway.current.pop("finePolicies")
    adapter = get_adapter("hotelbook")
    ctx = context(tenant, hb_supplier)
    snapshot = adapter.search(ctx, "hotel", criteria())[0]
    assert snapshot["fare"]["cancel"] == []
    gateway.current["finePolicies"] = policies
    gateway.current["isRemarkFreeFormAllowed"] = True
    detailed = adapter.revalidate(ctx, snapshot)
    assert Decimal(str(detailed["fare_rules"]["cancel"][0]["price"]["amount"])) == Decimal("120.25")
    assert detailed["snapshot"]["fare"]["isRemarkFreeFormAllowed"] is True
    assert detailed["snapshot"]["hotelbook"]["terms_source"] == "details"
    assert not any(call[1].endswith("/hotel/gateway/book") for call in gateway.calls)


def test_sandbox_city_lookup_is_bounded_and_never_caches_a_partial_dictionary(
    tenant, hb_supplier, gateway, monkeypatch
):
    adapter = get_adapter("hotelbook")
    ctx = context(tenant, hb_supplier)
    credential, config = adapter._config(ctx)
    calls = []

    def request(*args):
        calls.append(args)
        return [{"id": index, "name": "City"} for index in range(5000)]

    monkeypatch.setattr(adapter, "_request", request)
    with pytest.raises(AdapterError) as exc:
        adapter._dictionary(ctx, config, "geo/cities")
    assert exc.value.code == "TEST_HOTEL_REQUIRED"
    assert len(calls) == 1
    assert cache.get(adapter._dictionary_cache_key(credential, config, "geo/cities")) is None


def test_production_city_dictionary_keeps_complete_pagination(tenant, hb_supplier, gateway, monkeypatch):
    adapter = get_adapter("hotelbook")
    ctx = context(tenant, hb_supplier)
    credential, config = adapter._config(ctx)
    credential.environment = "production"
    monkeypatch.setattr(adapter, "_config", lambda ctx: (credential, config))
    pages = [[{"id": index, "name": "City"} for index in range(5000)], [{"id": 5001, "name": "Last"}]]
    monkeypatch.setattr(adapter, "_request", lambda *args: pages.pop(0))
    assert len(adapter._dictionary(ctx, config, "geo/cities")) == 5001
    assert not pages
