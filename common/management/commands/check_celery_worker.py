import time
import uuid

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from common.tasks import operational_probe


class Command(BaseCommand):
    help = "Проверяет фактическую доставку Redis → Celery без бизнес-операций"

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=int, default=30)

    def handle(self, *args, **options):
        timeout = options["timeout"]
        if not 1 <= timeout <= 120:
            raise CommandError("timeout должен быть от 1 до 120 секунд")
        key = f"operations:celery-probe:{uuid.uuid4().hex}"
        try:
            operational_probe.apply_async(args=[key], expires=timeout)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if cache.get(key) == "ok":
                    self.stdout.write(self.style.SUCCESS("Redis → Celery → shared cache: OK"))
                    return
                time.sleep(0.25)
            raise CommandError("Worker не подтвердил выполнение за отведённое время")
        finally:
            cache.delete(key)
