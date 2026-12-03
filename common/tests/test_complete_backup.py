import hashlib
import importlib.util
import json
import tarfile
from io import BytesIO, StringIO
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError

SPEC = importlib.util.spec_from_file_location(
    "verify_backup", Path(__file__).parents[2] / "deploy/verify_backup.py"
)
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


def build_snapshot(tmp_path, *, unsafe=False):
    payload = b"original media bytes"
    name = "../escape.txt" if unsafe else "documents/file.pdf"
    with tarfile.open(tmp_path / "media.tar.gz", "w:gz") as archive:
        entry = tarfile.TarInfo(name)
        entry.size = len(payload)
        archive.addfile(entry, BytesIO(payload))
    (tmp_path / "database.dump").write_bytes(b"PGDMPtest fixture")
    (tmp_path / "media-manifest.json").write_text(
        json.dumps(
            {"files": [{"path": name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}]}
        )
    )
    files = {}
    for filename in ["database.dump", "media.tar.gz", "media-manifest.json"]:
        content = (tmp_path / filename).read_bytes()
        files[filename] = {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 1, "files": files}))


def test_backup_detects_tampering_and_missing_media(tmp_path):
    build_snapshot(tmp_path)
    assert verifier.verify(tmp_path)["media_files"] == 1
    (tmp_path / "database.dump").write_bytes(b"PGDMPchanged")
    with pytest.raises(ValueError, match="Checksum"):
        verifier.verify(tmp_path)


def test_backup_rejects_archive_path_traversal_without_extracting(tmp_path):
    build_snapshot(tmp_path, unsafe=True)
    with pytest.raises(ValueError, match="Unsafe"):
        verifier.verify(tmp_path)
    assert not (tmp_path.parent / "escape.txt").exists()


def test_export_media_works_without_local_file_paths(tmp_path, settings):
    settings.STORAGES = {"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}}
    settings.MEDIA_STORAGE = "s3"
    default_storage.save("documents/v1.pdf", ContentFile(b"version1"))
    default_storage.save("documents/v2.pdf", ContentFile(b"version2"))
    destination = tmp_path / "export"
    manifest = tmp_path / "media-manifest.json"
    call_command("export_media", destination=str(destination), manifest=str(manifest), stdout=StringIO())
    rows = json.loads(manifest.read_text())["files"]
    assert len(rows) == 2
    assert (destination / "documents/v2.pdf").read_bytes() == b"version2"
    for row in rows:
        assert hashlib.sha256((destination / row["path"]).read_bytes()).hexdigest() == row["sha256"]
    with pytest.raises(CommandError, match="пустой"):
        call_command("export_media", destination=str(destination), manifest=str(manifest), stdout=StringIO())


def test_export_rejects_symlinks_and_recursive_destination(tmp_path, settings):
    media = tmp_path / "media"
    media.mkdir()
    settings.MEDIA_ROOT = media
    settings.MEDIA_STORAGE = "local"
    settings.STORAGES = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}}
    (media / "outside").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(CommandError, match="Ссылки"):
        call_command(
            "export_media",
            destination=str(tmp_path / "export"),
            manifest=str(tmp_path / "manifest.json"),
            stdout=StringIO(),
        )
    with pytest.raises(CommandError, match="внутри media"):
        call_command(
            "export_media",
            destination=str(media / "recursive"),
            manifest=str(tmp_path / "other.json"),
            stdout=StringIO(),
        )
