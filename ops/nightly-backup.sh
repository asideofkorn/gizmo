#!/bin/sh
# Nightly operator backup of personal-local with hash verification and retention.
# Each run appends one JSON line to backup-log.jsonl; a failure also shows a macOS notification.
set -u
RUNTIME="$HOME/.gizmo/local-postgres/runtime"
RELEASE="$RUNTIME/releases/current/venv/bin"
DEST_ROOT="$HOME/.gizmo/local-postgres/backups"
KEEP=14
export GIZMO_POSTGRES_DSN='host=/private/tmp/gizmo-pg-socket port=55439 dbname=gizmo_candidate user=gizmo_runtime'
export LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8
umask 077
mkdir -p "$DEST_ROOT" && chmod 700 "$DEST_ROOT"
LOG="$DEST_ROOT/backup-log.jsonl"
DEST="$DEST_ROOT/nightly-$(date +%Y%m%d-%H%M%S)"

log() {
  printf '{"time":"%s","status":"%s","backup":"%s","detail":"%s"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$(basename "$DEST")" "$2" >> "$LOG"
}
fail() {
  log failed "$1"
  /usr/bin/osascript -e "display notification \"Gizmo nightly backup failed: $1\" with title \"Gizmo backup\"" >/dev/null 2>&1 || true
  exit 1
}

"$RELEASE/gizmo-core-postgres" --root "$RUNTIME/profiles/operator" backup "$DEST" \
  > "$DEST_ROOT/last-run-output.txt" 2>&1 || fail "backup command failed; see last-run-output.txt"

# Recompute every hash the manifest records before counting the backup as good.
"$RELEASE/python" -I - "$DEST" <<'PY' || fail "hash verification failed"
import hashlib, json, sys
from pathlib import Path
dest = Path(sys.argv[1])
manifest = json.loads((dest / "manifest.json").read_text())
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
assert sha(dest / "database.json") == manifest["database_sha256"], "database.json"
for source_id, digest in manifest["originals"].items():
    assert sha(dest / "originals" / source_id) == digest, source_id
PY

COUNTS=$("$RELEASE/python" -I -c 'import json,sys; m=json.load(open(sys.argv[1])); t=m["table_counts"]; print("event_position=%s records=%s sources=%s receipts=%s" % (m["event_position"], t["records"], t["sources"], t["receipts"]))' "$DEST/manifest.json")

# Retention: keep the newest $KEEP verified nightly backups. Manual backups elsewhere are never touched.
ls -1d "$DEST_ROOT"/nightly-* 2>/dev/null | sort -r | tail -n +$((KEEP + 1)) | while read -r old; do
  rm -rf "$old"
done

log ok "$COUNTS"

# Fold the last week's per-call timings into the 90-day daily summaries (best effort; never fails the backup).
REPORT="$RUNTIME/releases/current/tools/gizmo_report.py"
[ -f "$REPORT" ] && "$RELEASE/python" -I "$REPORT" rollup >/dev/null 2>&1 || true
