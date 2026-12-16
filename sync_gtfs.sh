#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$SCRIPT_DIR/data"
STATE_DIR="$SCRIPT_DIR/.gtfs_state"
HASH_FILE="$STATE_DIR/last_sha256"
TMP_ZIP="/tmp/tisseo_gtfs_latest.zip"
LOG_FILE="$SCRIPT_DIR/sync_gtfs.log"
CONTAINER_NAME="tisseo"

mkdir -p "$DATA_DIR" "$STATE_DIR"
trap 'rm -f "$TMP_ZIP"' EXIT

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

run_docker() {
    if docker info >/dev/null 2>&1; then
        docker "$@"
    else
        sudo -n docker "$@"
    fi
}

python3 - "$TMP_ZIP" << 'EOF'
import json
import sys
import urllib.request
import zipfile

out_zip = sys.argv[1]
api_url = "https://data.toulouse-metropole.fr/api/explore/v2.1/catalog/datasets/tisseo-gtfs/records?limit=20"
headers = {"User-Agent": "tisseo-nano-sync/1.0"}

req = urllib.request.Request(api_url, headers=headers)
with urllib.request.urlopen(req, timeout=25) as resp:
    payload = json.loads(resp.read().decode("utf-8"))

zip_url = None
zip_name = None
for rec in payload.get("results", []):
    finfo = rec.get("file") or {}
    if isinstance(finfo, dict):
        fname = (finfo.get("filename") or "").lower()
        fmt = (finfo.get("format") or "").lower()
        if fmt == "zip" or fname.endswith(".zip"):
            zip_url = finfo.get("url")
            zip_name = finfo.get("filename")
            break

if not zip_url:
    raise SystemExit("Erreur : aucune URL de fichier .zip trouvée dans la réponse API.")

dl_req = urllib.request.Request(zip_url, headers=headers)
with urllib.request.urlopen(dl_req, timeout=90) as r, open(out_zip, "wb") as f:
    while True:
        chunk = r.read(65536)
        if not chunk:
            break
        f.write(chunk)

if not zipfile.is_zipfile(out_zip):
    raise SystemExit(f"Erreur : le fichier téléchargé ({zip_name}) n'est pas une archive ZIP valide.")
EOF

NEW_SHA="$(sha256sum "$TMP_ZIP" | awk '{print $1}')"
OLD_SHA=""
if [[ -f "$HASH_FILE" ]]; then
    OLD_SHA="$(cat "$HASH_FILE")"
fi

if [[ "$NEW_SHA" == "$OLD_SHA" ]]; then
    log "Archive GTFS inchangée ($NEW_SHA) — aucune mise à jour nécessaire."
    exit 0
fi

log "Nouvelle archive GTFS détectée ($NEW_SHA). Extraction vers $DATA_DIR..."

python3 - "$TMP_ZIP" "$DATA_DIR" << 'EOF'
import os
import shutil
import sys
import tempfile
import zipfile

zip_path, dest_dir = sys.argv[1], sys.argv[2]
wanted = ["trips.txt", "stop_times.txt", "routes.txt", "stops.txt"]

with tempfile.TemporaryDirectory() as tmpdir:
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        for fname in wanted:
            if fname in names:
                zf.extract(fname, path=tmpdir)
            elif fname in ("trips.txt", "stop_times.txt"):
                raise SystemExit(f"Fichier obligatoire manquant dans l'archive : {fname}")

    for fname in wanted:
        src = os.path.join(tmpdir, fname)
        if os.path.exists(src):
            shutil.move(src, os.path.join(dest_dir, fname))
EOF

printf '%s\n' "$NEW_SHA" > "$HASH_FILE"

if run_docker ps --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
    log "Redémarrage du conteneur $CONTAINER_NAME..."
    run_docker restart "$CONTAINER_NAME" >/dev/null
    sleep 10
fi

if curl -fsS -X POST "http://127.0.0.1:155/api/admin/refresh_static" >/dev/null 2>&1; then
    log "Application notifiée et caches statiques/métro rafraîchis (/api/admin/refresh_static)."
else
    log "Avertissement : notification /api/admin/refresh_static non joignable."
fi

if [[ -n "${GOTIFY_URL:-}" && -n "${GOTIFY_TOKEN:-}" ]]; then
    curl -fsS -X POST "${GOTIFY_URL%/}/message?token=${GOTIFY_TOKEN}" \
        -H "Content-Type: application/json" \
        -d "{\"title\":\"Tisséo Nano — GTFS mis à jour\",\"message\":\"Nouvelle archive GTFS injectée (${NEW_SHA:0:12}).\",\"priority\":3}" >/dev/null 2>&1 || true
fi

log "Mise à jour GTFS terminée avec succès."