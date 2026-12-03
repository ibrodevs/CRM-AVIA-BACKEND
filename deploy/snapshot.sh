#!/usr/bin/env bash
# One-off complete snapshot. Scheduling/retention are agreed separately.
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")/.."
compose=(docker compose -f docker-compose.prod.yml)
if [[ -z "${COMPOSE_OVERLAY:-}" && -f .runtime/deployment-overlay ]]; then
  COMPOSE_OVERLAY="$(cat .runtime/deployment-overlay)"
fi
if [[ -n "${COMPOSE_OVERLAY:-}" ]]; then compose+=(-f "$COMPOSE_OVERLAY"); fi
for service in web jobs scheduler; do
 if [[ -n "$("${compose[@]}" ps --status running -q "$service")" ]]; then
  echo 'Stop web/jobs/scheduler before taking a consistent snapshot.' >&2
  exit 1
 fi
done
snapshot="$(pwd)/.runtime/backups/full-$(date -u +%Y%m%dT%H%M%SZ)-$RANDOM"
mkdir -m 700 "$snapshot"
chown 1000:1000 "$snapshot"
"${compose[@]}" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$snapshot/database.dump"
"${compose[@]}" exec -T db pg_restore --list < "$snapshot/database.dump" > "$snapshot/database-contents.txt"
"${compose[@]}" run --rm --no-deps -v "$snapshot:/backup" web python manage.py export_media --destination /backup/media --manifest /backup/media-manifest.json
tar -C "$snapshot/media" -czf "$snapshot/media.tar.gz" .
python3 - "$snapshot" "$(git rev-parse HEAD)" <<'PY'
import datetime, hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
files = {}
for name in ['database.dump', 'media.tar.gz', 'media-manifest.json']:
    path = root / name
    path.chmod(0o600)
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    files[name] = {'bytes': path.stat().st_size, 'sha256': digest.hexdigest()}
(root / 'manifest.json').write_text(json.dumps({'version': 1, 'commit': sys.argv[2], 'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'files': files}))
PY
python3 deploy/verify_backup.py "$snapshot"
echo "Complete snapshot: $snapshot"
