#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${DATA_DIR:-$SCRIPT_DIR/data}"
STATE_DIR="${STATE_DIR:-$SCRIPT_DIR/.gtfs_state}"
HASH_FILE="$STATE_DIR/last_sha256"
TMP_ZIP="/tmp/tisseo_gtfs_latest.zip"
LOG_FILE="${LOG_FILE:-$SCRIPT_DIR/sync_gtfs.log}"
CONTAINER_NAME="${CONTAINER_NAME:-tisseo}"

mkdir -p "$DATA_DIR" "$STATE_DIR"

ENV_FILE="$SCRIPT_DIR/.env"
if [[ -f "$ENV_FILE" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line// }" || "$line" =~ ^[[:space:]]*# ]] && continue
        line="${line#export }"
        [[ "$line" != *=* ]] && continue
        key="${line%%=*}"
        val="${line#*=}"
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        if [[ "$val" =~ ^\"(.*)\"$ ]]; then
            val="${BASH_REMATCH[1]}"
        elif [[ "$val" =~ ^\'(.*)\'$ ]]; then
            val="${BASH_REMATCH[1]}"
        fi
        export "$key=$val"
    done < "$ENV_FILE"
fi

trap 'rm -f "$TMP_ZIP"' EXIT

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

is_build_context() {
    if [[ "${IN_DOCKERFILE:-0}" == "1" || "${DOCKER_BUILD:-0}" == "1" ]]; then
        return 0
    fi
    if [[ -f "/.dockerenv" ]] && ! docker info >/dev/null 2>&1; then
        return 0
    fi
    return 1
}

run_docker() {
    if ! command -v docker >/dev/null 2>&1; then
        return 127
    fi
    if docker info >/dev/null 2>&1; then
        docker "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo -n docker "$@"
    else
        return 126
    fi
}

python3 - "$TMP_ZIP" << 'PYEOF'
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
candidates = []
for rec in payload.get("results", []):
    finfo = rec.get("file") or {}
    if isinstance(finfo, dict):
        fname = (finfo.get("filename") or "").strip()
        fmt = (finfo.get("format") or "").strip().lower()
        url = finfo.get("url")
        if url and (fmt == "zip" or fname.lower().endswith(".zip")):
            candidates.append((fname, url))

candidates.sort(key=lambda item: (
    0 if "gtfs" in item[0].lower() else (1 if "netex" not in item[0].lower() else 2),
    item[0].lower(),
))

if candidates:
    zip_name, zip_url = candidates[0]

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
PYEOF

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

python3 - "$TMP_ZIP" "$DATA_DIR" << 'PYEOF'
import os
import shutil
import sys
import tempfile
import zipfile

zip_path, dest_dir = sys.argv[1], sys.argv[2]
wanted = ["trips.txt", "stop_times.txt", "routes.txt", "stops.txt"]
required = {"trips.txt", "stop_times.txt"}

with tempfile.TemporaryDirectory() as tmpdir:
    with zipfile.ZipFile(zip_path, "r") as zf:
        member_by_base = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            base = os.path.basename(info.filename)
            if base in wanted and base not in member_by_base:
                member_by_base[base] = info.filename

        for req_name in required:
            if req_name not in member_by_base:
                raise SystemExit(f"Fichier obligatoire manquant dans l'archive : {req_name}")

        extracted = []
        for fname, member in member_by_base.items():
            tmp_target = os.path.join(tmpdir, fname)
            with zf.open(member) as src_f, open(tmp_target, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            if os.path.getsize(tmp_target) == 0:
                raise SystemExit(f"Fichier extrait vide : {fname}")
            extracted.append(fname)

    for fname in extracted:
        shutil.move(os.path.join(tmpdir, fname), os.path.join(dest_dir, fname))
PYEOF

printf '%s\n' "$NEW_SHA" > "$HASH_FILE"

if is_build_context; then
    log "Mode build détecté : fichiers GTFS extraits, redémarrage/notification ignorés."
    exit 0
fi

if [[ -n "${GOTIFY_URL:-}" && -n "${GOTIFY_TOKEN:-}" ]]; then
    if curl -fsS -X POST "${GOTIFY_URL%/}/message?token=${GOTIFY_TOKEN}" \
        -H "Content-Type: application/json" \
        -d "{\"title\":\"Tisséo Nano — GTFS mis à jour\",\"message\":\"Nouvelle archive GTFS injectée (${NEW_SHA:0:12}).\",\"priority\":3}" >/dev/null; then
        log "Notification Gotify envoyée."
    else
        log "Avertissement : échec de l'envoi de la notification Gotify."
    fi
else
    log "Avertissement : GOTIFY_URL ou GOTIFY_TOKEN vide, notification Gotify ignorée."
fi

if run_docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER_NAME"; then
    log "Redémarrage du conteneur $CONTAINER_NAME (non bloquant)..."
    run_docker restart "$CONTAINER_NAME" >/dev/null || true
else
    log "Conteneur $CONTAINER_NAME non démarré : redémarrage ignoré."
fi

log "Mise à jour GTFS terminée avec succès."
