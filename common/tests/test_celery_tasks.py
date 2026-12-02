from datetime import timedelta

import pytest
from django.utils import timezone

from common.jobs import JobRetry, enqueue, job_handler
from common.models import BackgroundJob
from common.tasks import consume_background_jobs, run_periodic_checks
from tenancy.context import get_current_tenant_id

pytestmark = pytest.mark.django_db


@job_handler("test.celery.echo")
def echo(job):
    assert get_current_tenant_id() == job.tenant_id
    return {"value": job.payload["value"]}


@job_handler("test.celery.retry", max_attempts=2)
def retry(job):
    raise JobRetry("later", delay_seconds=60)


def test_celery_consumes_durable_jobs_and_honors_cancellation(tenant):
    job = enqueue("test.celery.echo", {"value": 42}, tenant_id=tenant.pk)
    cancelled = enqueue("test.celery.echo", {"value": 0}, tenant_id=tenant.pk)
    BackgroundJob.objects.filter(pk=cancelled.pk).update(status="cancelled")
    future = enqueue("test.celery.echo", {"value": 1}, tenant_id=tenant.pk, run_after=timezone.now() + timedelta(hours=1))
    consume_background_jobs.apply(throw=True)
    job.refresh_from_db()
    future.refresh_from_db()
    cancelled.refresh_from_db()
    assert job.status == "succeeded" and job.result == {"value": 42}
    assert future.status == "queued"
    assert cancelled.status == "cancelled"
    assert job.locked_by == ""


def test_celery_preserves_retry_schedule_and_periodic_checks(tenant):
    job = enqueue("test.celery.retry", tenant_id=tenant.pk)
    consume_background_jobs.apply(throw=True)
    job.refresh_from_db()
    assert job.status == "queued" and job.run_after > timezone.now()
    assert job.attempts == 1
    run_periodic_checks.apply(throw=True)
