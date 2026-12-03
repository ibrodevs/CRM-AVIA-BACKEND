from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from common.models import BackgroundJob

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("heartbeat_missing", [False, True])
def test_ready_returns_503_when_running_work_stopped_progressing(settings, heartbeat_missing):
    cutoff = timezone.now() - timedelta(seconds=settings.JOB_RUNNER["STALE_AFTER_SECONDS"] + 10)
    BackgroundJob.objects.create(
        kind="test.readiness",
        status="running",
        locked_at=cutoff,
        heartbeat_at=None if heartbeat_missing else cutoff,
    )
    response = APIClient().get("/health/ready/")
    assert response.status_code == 503
    assert response.json()["checks"]["job_runner"] == "stale"


def test_ready_accepts_active_and_future_work(settings):
    BackgroundJob.objects.create(
        kind="test.readiness", status="running", locked_at=timezone.now(), heartbeat_at=timezone.now()
    )
    BackgroundJob.objects.create(
        kind="test.readiness", status="queued", run_after=timezone.now() + timedelta(days=1)
    )
    assert APIClient().get("/health/ready/").status_code == 200


def test_openapi_describes_both_integration_headers_as_required_together():
    from drf_spectacular.generators import SchemaGenerator

    schema = SchemaGenerator().get_schema(public=True)
    security = schema["paths"]["/api/v1/orders/"]["get"]["security"]
    assert {"integrationToken": [], "integrationKey": []} in security
    definitions = schema["components"]["securitySchemes"]
    assert definitions["integrationKey"]["name"] == "X-API-Key"
    assert definitions["integrationToken"]["name"] == "X-API-Token"


def test_worker_probe_roundtrip_and_invalid_probe_keys(monkeypatch):
    from io import StringIO

    from django.core.management import call_command

    from common.tasks import operational_probe

    monkeypatch.setattr(operational_probe, "apply_async", lambda args, **kwargs: operational_probe(*args))
    output = StringIO()
    call_command("check_celery_worker", timeout=1, stdout=output)
    assert "OK" in output.getvalue()
    with pytest.raises(ValueError, match="Invalid probe"):
        operational_probe("unrelated-cache-key")


def test_operator_can_assign_tasks_using_safe_tenant_staff_directory(
    tenant, other_tenant, operator_client, operator_user
):
    from conftest import make_user

    colleague = make_user(
        tenant, "task-colleague@test.local", "operator", first_name="Коллега", position="Специалист"
    )
    suspended = make_user(tenant, "task-suspended@test.local")
    suspended.status = "suspended"
    suspended.save(update_fields=["status"])
    foreign = make_user(other_tenant, "task-foreign@test.local", "operator")
    response = operator_client.get("/api/v1/user-directory/")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["results"]}
    assert str(colleague.pk) in rows and str(operator_user.pk) in rows
    assert str(suspended.pk) not in rows and str(foreign.pk) not in rows
    assert set(rows[str(colleague.pk)]) == {"id", "full_name", "email", "position"}
    assert operator_client.get("/api/v1/users/").status_code == 403


@pytest.mark.django_db(transaction=True)
def test_long_job_renews_all_claims_without_reclaiming_other_workers(settings):
    import time

    from common.jobs import enqueue, job_handler
    from common.management.commands.run_jobs import Command

    observed = []

    @job_handler("test.operations.long_job")
    def slow(job):
        previous = job.heartbeat_at
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job.refresh_from_db()
            if job.heartbeat_at > previous:
                break
            time.sleep(0.05)
        observed.append(job.heartbeat_at > previous)
        return {"renewed": True}

    settings.JOB_RUNNER = {**settings.JOB_RUNNER, "HEARTBEAT_SECONDS": 0.1}
    job = enqueue("test.operations.long_job")
    runner = Command()
    runner.cfg = settings.JOB_RUNNER
    runner.worker_id = "readiness-heartbeat-test"
    runner.stopping = False
    runner.run_pass()
    job.refresh_from_db()
    assert observed == [True]
    assert job.status == "succeeded"


def test_https_redirect_preserves_local_container_health_probes(settings):
    settings.SECURE_SSL_REDIRECT = True
    settings.ALLOWED_HOSTS = ['testserver']
    client = APIClient()
    assert client.get('/health/live/').status_code == 200
    assert client.get('/health/ready/').status_code == 200
    response = client.get('/api/v1/orders/')
    assert response.status_code == 301
    assert response['Location'].startswith('https://')
