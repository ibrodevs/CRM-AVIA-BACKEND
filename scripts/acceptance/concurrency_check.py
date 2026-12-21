"""Explicit local-only concurrency acceptance; no provider or financial calls."""

import json
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import perf_counter

import pytest

from conftest import make_user
from crm.models import Person
from offers.models import ProposalDraftRevision, ProposalWorkspace
from orders.models import Order


class HttpResult:
    def __init__(self, response):
        self.status_code = response.status
        self.text = response.read().decode()
        self.ok = 200 <= self.status_code < 300

    def json(self):
        return json.loads(self.text)


class Session:
    def __init__(self):
        self.headers = {}

    def request(self, method, url, json=None, timeout=30):
        import json as encoder

        request = urllib.request.Request(
            url,
            method=method,
            data=encoder.dumps(json).encode() if json is not None else None,
            headers={**self.headers, "Content-Type": "application/json"},
        )
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return HttpResult(response)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        pass


pytestmark = pytest.mark.django_db(transaction=True)


def test_10_and_20_concurrent_operators(live_server, tenant, settings, tmp_path):
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "localhost", "127.0.0.1"]
    assert settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"
    base = live_server.url + "/api/v1/"
    assert live_server.url.startswith(("http://localhost:", "http://127.0.0.1:"))
    users = [make_user(tenant, f"load-{i}@test.local", "operator") for i in range(20)]
    people = [
        Person.objects.create(tenant=tenant, surname="Нагрузочный", given_name=str(i)) for i in range(20)
    ]
    report = {"environment": "local PostgreSQL + Django live_server; not production capacity", "phases": []}
    clients = []
    for user in users:
        session = Session()
        response = session.post(
            base + "auth/login/", json={"login": user.email, "password": "Str0ng-Pass-123!"}, timeout=20
        )
        assert response.status_code == 200, response.text
        session.headers["Authorization"] = "Bearer " + response.json()["access"]
        clients.append(session)

    for count in [10, 20]:
        barrier = Barrier(count)

        def run(index, barrier=barrier, count=count):
            session = clients[index]
            timings = []

            def call(path, method="GET", body=None):
                start = perf_counter()
                response = session.request(method, base + path, json=body, timeout=45)
                timings.append(
                    {
                        "path": path.split("/")[0],
                        "method": method,
                        "ms": round((perf_counter() - start) * 1000, 2),
                        "status": response.status_code,
                    }
                )
                assert response.ok, (path, response.status_code, response.text[:500])
                return response.json()

            barrier.wait(timeout=15)
            created = call(
                "orders/",
                "POST",
                {
                    "request_type": "individual",
                    "client_person": str(people[index].pk),
                    "purpose": f"QA concurrent {count}/{index}",
                    "base_currency": "RUB",
                },
            )
            detail = call("orders/" + created["id"] + "/")
            changed = call(
                "orders/" + created["id"] + "/",
                "PATCH",
                {"version": detail["version"], "purpose": f"QA saved {count}/{index}"},
            )
            assert changed["version"] == detail["version"] + 1
            assert changed["purpose"] == f"QA saved {count}/{index}"
            registry = call("orders/")
            assert created["id"] in {row["id"] for row in registry["results"]}
            return {"id": created["id"], "number": created["number"], "timings": timings}

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(run, range(count)))
        assert len({r["number"] for r in results}) == count
        times = sorted(t["ms"] for r in results for t in r["timings"])
        assert Order.objects.filter(tenant=tenant, purpose__startswith=f"QA saved {count}/").count() == count
        report["phases"].append(
            {
                "operators": count,
                "requests": len(times),
                "errors": 0,
                "elapsed_seconds": round(perf_counter() - start, 2),
                "median_ms": times[len(times) // 2],
                "p95_ms": times[min(len(times) - 1, int(len(times) * 0.95))],
                "max_ms": times[-1],
            }
        )

    # Two independent operators open one order at the same version.
    session = clients[0]
    shared = session.post(
        base + "orders/",
        json={
            "request_type": "individual",
            "client_person": str(people[0].pk),
            "purpose": "QA shared",
            "base_currency": "RUB",
        },
        timeout=20,
    ).json()
    barrier = Barrier(2)

    def race(index):
        barrier.wait(timeout=10)
        r = clients[index].patch(
            base + "orders/" + shared["id"] + "/",
            json={"version": shared["version"], "purpose": f"QA winner {index}"},
            timeout=30,
        )
        return r.status_code

    # Grant visibility through the existing reassignment/visibility configuration in DB.
    for user in users[:2]:
        user.order_visibility = "tenant"
        user.save(update_fields=["order_visibility"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(race, range(2)))
    assert sorted(statuses) == [200, 409], statuses
    assert Order.objects.get(pk=shared["id"]).version == shared["version"] + 1
    report["same_order_conflict"] = {"responses": sorted(statuses), "one_winner": True}

    proposal = session.post(base + "proposals/", json={"order": shared["id"], "currency": "RUB"}, timeout=20)
    assert proposal.status_code == 201, proposal.text
    path = base + "proposals/" + proposal.json()["id"] + "/workspace/"
    current = session.get(path, timeout=20).json()
    barrier = Barrier(2)

    def race_proposal(index):
        barrier.wait(timeout=10)
        r = clients[index].put(
            path,
            json={
                "version": current["version"],
                "draft": {**current["draft"], "title": f"QA winner {index}"},
            },
            timeout=30,
        )
        return r.status_code

    before = ProposalDraftRevision.objects.count()
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(race_proposal, range(2)))
    assert sorted(statuses) == [200, 409], statuses
    assert ProposalWorkspace.objects.get(proposal_id=proposal.json()["id"]).version == current["version"] + 1
    revisions = ProposalDraftRevision.objects.filter(workspace__proposal_id=proposal.json()["id"])
    assert revisions.filter(version=current["version"] + 1).count() == 1
    assert revisions.filter(version=current["version"]).count() == 1
    assert revisions.count() == before + 2  # initial snapshot and the one winning edit
    report["same_proposal_conflict"] = {"responses": sorted(statuses), "one_winner": True}
    output = Path(os.environ.get("CRM_SYSTEM_OUTPUT", tmp_path))
    output.mkdir(parents=True, exist_ok=True)
    (output / "concurrency.json").write_text(json.dumps(report, indent=2))
    for session in clients:
        session.close()
