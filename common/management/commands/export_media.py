import hashlib
import json
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Экспортирует все media через Storage API с SHA-256, без удаления источников"

    def add_arguments(self, parser):
        parser.add_argument("--destination", required=True)
        parser.add_argument("--manifest", required=True)

    def handle(self, *args, **options):
        destination = Path(options["destination"]).resolve()
        manifest = Path(options["manifest"]).resolve()
        if getattr(settings, "MEDIA_STORAGE", "local") == "local" and destination.is_relative_to(
            Path(settings.MEDIA_ROOT).resolve()
        ):
            raise CommandError("Каталог экспорта не должен находиться внутри media")
        if manifest.is_relative_to(destination):
            raise CommandError("Манифест должен храниться отдельно от экспортируемых файлов")
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(destination.iterdir()) or manifest.exists():
            raise CommandError("Экспорт требует пустой каталог и новый манифест")
        manifest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        entries = []

        def visit(prefix=""):
            if isinstance(default_storage, FileSystemStorage):
                source_path = Path(default_storage.path(prefix))
                if source_path.is_symlink() or not source_path.resolve().is_relative_to(
                    Path(settings.MEDIA_ROOT).resolve()
                ):
                    raise CommandError("Ссылки и пути вне media не экспортируются")
            directories, files = default_storage.listdir(prefix)
            for name in sorted(files):
                key = PurePosixPath(prefix) / name
                if (
                    key.is_absolute()
                    or any(part in (".", "..") for part in key.parts)
                    or "/" in name
                    or "\\" in name
                ):
                    raise CommandError("Недопустимый путь объекта")
                if (
                    isinstance(default_storage, FileSystemStorage)
                    and Path(default_storage.path(str(key))).is_symlink()
                ):
                    raise CommandError("Ссылки не экспортируются")
                target = destination.joinpath(*key.parts)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if not target.resolve().is_relative_to(destination):
                    raise CommandError("Путь выходит за каталог экспорта")
                digest = hashlib.sha256()
                size = 0
                with default_storage.open(str(key), "rb") as source, target.open("xb") as output:
                    target.chmod(0o600)
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                entries.append({"path": str(key), "bytes": size, "sha256": digest.hexdigest()})
            for name in sorted(directories):
                if name in (".", "..") or "/" in name or "\\" in name:
                    raise CommandError("Недопустимый каталог объекта")
                visit(str(PurePosixPath(prefix) / name))

        visit()
        with manifest.open("x") as output:
            manifest.chmod(0o600)
            json.dump({"version": 1, "files": entries}, output, ensure_ascii=False)
        self.stdout.write(f"Exported and hashed {len(entries)} media files")
