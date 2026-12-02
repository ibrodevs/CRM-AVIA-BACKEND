import hashlib
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError


def digest(handle):
    result = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        result.update(chunk)
    return result.hexdigest()


class Command(BaseCommand):
    help = "Копирует локальные media в S3, сверяя SHA-256; оригиналы не удаляет"

    def add_arguments(self, parser):
        parser.add_argument("--source", default=str(settings.MEDIA_ROOT))
        parser.add_argument("--apply", action="store_true", help="Копировать (по умолчанию только проверка)")

    def handle(self, *args, **options):
        if settings.MEDIA_STORAGE != "s3":
            raise CommandError("Нужна настройка MEDIA_STORAGE=s3")
        source = Path(options["source"]).resolve()
        if not source.is_dir():
            raise CommandError("Каталог media не найден")
        copied = existing = pending = 0
        for path in sorted(source.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            if source not in path.resolve().parents:
                raise CommandError("Файл выходит за пределы исходного каталога")
            name = path.relative_to(source).as_posix()
            with path.open("rb") as handle:
                expected = digest(handle)
            if default_storage.exists(name):
                with default_storage.open(name, "rb") as remote:
                    if digest(remote) != expected:
                        raise CommandError(f"Конфликт содержимого: {name}")
                existing += 1
                continue
            pending += 1
            if not options["apply"]:
                continue
            with path.open("rb") as handle:
                saved = default_storage.save(name, File(handle))
            if saved != name:
                raise CommandError(f"Имя объекта изменилось: {name}; остановка для проверки")
            with default_storage.open(name, "rb") as remote:
                if digest(remote) != expected:
                    raise CommandError(f"Ошибка контрольной суммы: {name}")
            copied += 1
        self.stdout.write(f"verified_existing={existing} pending={pending} copied={copied} apply={options['apply']}")
