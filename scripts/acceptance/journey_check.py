"""Explicit paired frontend/backend check; no provider or production credentials."""

import json
import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from crm.models import Person

pytestmark = pytest.mark.django_db(transaction=True)


def test_real_browser_journey(live_server, admin_user, settings, tmp_path):
    assert settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"
    assert settings.ALLOW_MOCK_ADAPTER
    assert not settings.HBPRO_ALLOW_ENV_FALLBACK
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "localhost", "127.0.0.1"]
    person = Person.objects.create(
        tenant=admin_user.tenant,
        surname="Проверкин",
        given_name="Семён",
        birth_date=date(1990, 1, 1),
        gender="male",
        citizenship="RU",
    )
    frontend = Path(os.environ.get("CRM_FRONTEND_ROOT", Path.cwd().parent / "CRM-Admin")).resolve()
    output = Path(os.environ.get("CRM_SYSTEM_OUTPUT", tmp_path / "browser")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    data = tmp_path / "input.json"
    data.write_text(
        json.dumps(
            {
                "login": admin_user.email,
                "password": "Str0ng-Pass-123!",
                "person": str(person.pk),
                "output": str(output),
            }
        )
    )
    data.chmod(0o600)
    env = {**os.environ, "BACKEND_URL": live_server.url}
    run = subprocess.run(
        ["node", "test/system/journey.mjs", str(data)],
        cwd=frontend,
        env=env,
        capture_output=True,
        text=True,
        timeout=420,
    )
    (output / "browser-process.log").write_text(run.stdout + run.stderr)
    assert run.returncode == 0, (run.stdout + run.stderr)[-6000:]

    from offers.models import ProposalPublication
    from services.models import OrderService

    assert ProposalPublication.objects.count() == 3
    assert OrderService.objects.count() == 1
    assert OrderService.objects.get().status == "proposed"
    assert (
        str(OrderService.objects.get().client_total) == "1234.56"
    )  # later draft does not change agreed order terms
    assert Person.objects.filter(surname="Проверкин").count() == 1
