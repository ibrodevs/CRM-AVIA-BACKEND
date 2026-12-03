#!/usr/bin/env python3
"""Offline integrity verification. Does not restore or execute archive contents."""

import hashlib
import json
import sys
import tarfile
from pathlib import Path, PurePosixPath


def sha256(handle):
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def verify(folder):
    root = Path(folder)
    manifest = json.loads((root / "manifest.json").read_text())
    expected_names = {"database.dump", "media.tar.gz", "media-manifest.json"}
    if manifest.get("version") != 1 or set(manifest.get("files", {})) != expected_names:
        raise ValueError("Incomplete backup manifest")
    for name, expected in manifest["files"].items():
        file = root / name
        with file.open("rb") as handle:
            if file.stat().st_size != expected["bytes"] or sha256(handle) != expected["sha256"]:
                raise ValueError(f"Checksum mismatch: {name}")
    with (root / "database.dump").open("rb") as handle:
        if handle.read(5) != b"PGDMP":
            raise ValueError("Not a PostgreSQL custom-format dump")
    media = json.loads((root / "media-manifest.json").read_text())
    rows = media["files"]
    expected = {row["path"]: row for row in rows}
    if len(expected) != len(rows):
        raise ValueError("Duplicate media manifest entries")
    seen = set()
    with tarfile.open(root / "media.tar.gz", "r:gz") as archive:
        for member in archive:
            key = PurePosixPath(member.name)
            if key.is_absolute() or ".." in key.parts or member.issym() or member.islnk():
                raise ValueError("Unsafe archive member")
            if member.isdir():
                continue
            name = str(key)
            if not member.isfile() or name not in expected or name in seen:
                raise ValueError("Unexpected or duplicate media object")
            with archive.extractfile(member) as handle:
                if member.size != expected[name]["bytes"] or sha256(handle) != expected[name]["sha256"]:
                    raise ValueError("Media content mismatch")
            seen.add(name)
    if seen != set(expected):
        raise ValueError("Media objects are missing")
    return {"database": "checksum and header OK", "media_files": len(seen), "media": "all checksums OK"}


if __name__ == "__main__":
    try:
        print(json.dumps(verify(sys.argv[1]), ensure_ascii=False))
    except (OSError, ValueError, KeyError, tarfile.TarError, IndexError) as exc:
        print(f"Backup verification failed: {exc}", file=sys.stderr)
        sys.exit(1)
