"""Celery entry points around the durable job ledger and transactional outbox."""

import logging
import socket
import uuid
from contextlib import contextmanager

from celery import shared_task
from django.conf import settings
from django.core.management import call_command
from django.db import connection

from common.management.commands.run_jobs import Command as JobRunner

logger = logging.getLogger("travelhub.jobs")
CONSUMER_LOCK_KEY = 0x7472_6157


@contextmanager
def consumer_lock():
    """Only one periodic consumer at a time; a slow pass must not be reclaimed."""
    acquired = True
    is_pg = connection.vendor == "postgresql"
    if is_pg:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [CONSUMER_LOCK_KEY])
            acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired and is_pg:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [CONSUMER_LOCK_KEY])


@shared_task(name="common.consume_background_jobs", ignore_result=True)
def consume_background_jobs():
    with consumer_lock() as acquired:
        if not acquired:
            return
        runner = JobRunner()
        runner.cfg = settings.JOB_RUNNER
        runner.worker_id = f"celery-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        runner.stopping = False
        # Avoid command.handle(): it installs signal handlers owned by Celery.
        runner.run_pass()


@shared_task(name="common.run_periodic_checks", ignore_result=True)
def run_periodic_checks():
    # This command already guards all scheduled handlers with an advisory lock.
    call_command("run_scheduled_jobs")


@shared_task(name="common.operational_probe", ignore_result=True)
def operational_probe(key):
    """No suppliers, financial actions or user records: only a short-lived probe."""
    from django.core.cache import cache

    if not isinstance(key, str) or not key.startswith("operations:celery-probe:"):
        raise ValueError("Invalid probe key")
    cache.set(key, "ok", timeout=120)
