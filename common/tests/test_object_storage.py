from io import StringIO

import pytest
from django.core.files.storage import InMemoryStorage
from django.core.management import call_command
from django.core.management.base import CommandError


def test_media_copy_is_dry_run_verified_and_never_overwrites(tmp_path, settings, monkeypatch):
    from common.management.commands import copy_media_to_s3

    settings.MEDIA_STORAGE = "s3"
    storage = InMemoryStorage()
    monkeypatch.setattr(copy_media_to_s3, "default_storage", storage)
    folder = tmp_path / "documents" / "tenant"
    folder.mkdir(parents=True)
    (folder / "test.pdf").write_bytes(b"%PDF preserved original")
    call_command("copy_media_to_s3", source=str(tmp_path), stdout=StringIO())
    assert not storage.exists("documents/tenant/test.pdf")
    call_command("copy_media_to_s3", source=str(tmp_path), apply=True, stdout=StringIO())
    with storage.open("documents/tenant/test.pdf", "rb") as handle:
        assert handle.read() == b"%PDF preserved original"
    call_command("copy_media_to_s3", source=str(tmp_path), apply=True, stdout=StringIO())
    (folder / "test.pdf").write_bytes(b"%PDF conflicting original")
    with pytest.raises(CommandError, match="Конфликт"):
        call_command("copy_media_to_s3", source=str(tmp_path), apply=True, stdout=StringIO())
    assert (folder / "test.pdf").read_bytes() == b"%PDF conflicting original"


@pytest.mark.django_db
def test_documents_upload_download_and_versions_need_no_local_path(admin_client, settings):
    import json

    from django.core.files.uploadedfile import SimpleUploadedFile

    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
    created = admin_client.post("/api/v1/documents/", {
        "document": json.dumps({"title": "S3-совместимый документ", "kind": "other"}),
        "file": SimpleUploadedFile("test.pdf", b"%PDF version one", content_type="application/pdf"),
    }, format="multipart")
    assert created.status_code == 201, created.content
    doc = created.json()
    version = admin_client.post(f"/api/v1/documents/{doc['id']}/versions/", {
        "reason": "Новая редакция", "file": SimpleUploadedFile("test.pdf", b"%PDF version two", content_type="application/pdf"),
    }, format="multipart")
    assert version.status_code == 201, version.content
    for number, expected in [(1, b"%PDF version one"), (2, b"%PDF version two")]:
        response = admin_client.get(f"/api/v1/documents/{doc['id']}/download/", {"file_version": number})
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == expected
