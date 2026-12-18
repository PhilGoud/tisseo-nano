#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$SCRIPT_DIR/data"
STATE_DIR="$SCRIPT_DIR/.ban_state"
HASH_FILE="$STATE_DIR/last_sha256"
TMP_GZ="/tmp/ban_adresses_31_latest.csv.gz"
LOG_FILE="$SCRIPT_DIR/sync_ban_31.log"
BAN_URL="https://adresse.data.gouv.fr/data/ban/adresses/latest/csv/adresses-31.csv.gz"
CONTAINER_NAME="tisseo"

mkdir -p "$DATA_DIR" "$STATE_DIR"

if [[ -f "$SCRIPT_DIR/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_DIR/.env"
    set +a
fi
trap 'rm -f "$TMP_GZ"' EXIT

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

log "Téléchargement de la base BAN 31 depuis $BAN_URL..."
python3 - "$BAN_URL" "$TMP_GZ" << 'EOF'
import sys
import urllib.request

url, out_gz = sys.argv[1], sys.argv[2]
headers = {"User-Agent": "tisseo-nano-ban-sync/1.0"}

req = urllib.request.Request(url, headers=headers)
with urllib.request.urlopen(req, timeout=120) as resp, open(out_gz, "wb") as f:
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        f.write(chunk)
EOF

NEW_SHA="$(sha256sum "$TMP_GZ" | awk '{print $1}')"
OLD_SHA=""
if [[ -f "$HASH_FILE" ]]; then
    OLD_SHA="$(cat "$HASH_FILE")"
fi

if [[ "$NEW_SHA" == "$OLD_SHA" ]]; then
    log "Archive BAN 31 inchangée ($NEW_SHA) — aucune mise à jour nécessaire."
    exit 0
fi

log "Nouvelle archive BAN 31 détectée ($NEW_SHA). Agrégation des rues vers $DATA_DIR/streets_31.csv..."

python3 - "$TMP_GZ" "$DATA_DIR/streets_31.csv" << 'EOF'
import csv
import gzip
import os
import sys
import tempfile

gz_path, out_csv = sys.argv[1], sys.argv[2]

# Clé : (nom_voie_clean, code_postal, nom_commune_clean) -> [sum_lat, sum_lon, count]
streets = {}

with gzip.open(gz_path, mode="rt", encoding="utf-8", errors="replace", newline="") as f:
    # Les fichiers BAN utilisent généralement ';' comme séparateur
    sample = f.read(4096)
    f.seek(0)
    delim = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.DictReader(f, delimiter=delim)

    for row in reader:
        voie = " ".join((row.get("nom_voie") or "").split()).strip()
        if not voie or voie.upper() in ("VOIE INCONNUE", "SANS NOM DE VOIE"):
            continue

        commune = " ".join((row.get("nom_commune") or "").split()).strip()
        postcode = (row.get("code_postal") or "").strip()

        lat_raw = (row.get("lat") or "").strip()
        lon_raw = (row.get("lon") or "").strip()
        if not lat_raw or not lon_raw:
            continue

        try:
            lat = float(lat_raw)
            lon = float(lon_raw)
        except ValueError:
            continue

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue

        key = (voie, postcode, commune)
        acc = streets.get(key)
        if acc is None:
            streets[key] = [lat, lon, 1]
        else:
            acc[0] += lat
            acc[1] += lon
            acc[2] += 1

if not streets:
    raise SystemExit("Erreur : aucune rue exploitée depuis l'archive BAN 31.")

out_dir = os.path.dirname(os.path.abspath(out_csv))
os.makedirs(out_dir, exist_ok=True)
fd, tmp_out = tempfile.mkstemp(prefix=".streets_31_", suffix=".csv", dir=out_dir)
os.close(fd)

try:
    with open(tmp_out, mode="w", encoding="utf-8", newline="") as out_f:
        writer = csv.writer(out_f)
        writer.writerow(["street_name", "postcode", "commune", "lat", "lon", "points_count"])
        for (voie, postcode, commune), (sum_lat, sum_lon, cnt) in sorted(
            streets.items(), key=lambda kv: (kv[0][2].lower(), kv[0][0].lower(), kv[0][1])
        ):
            writer.writerow([
                voie,
                postcode,
                commune,
                f"{sum_lat / cnt:.6f}",
                f"{sum_lon / cnt:.6f}",
                cnt,
            ])
    os.replace(tmp_out, out_csv)
except Exception:
    if os.path.exists(tmp_out):
        os.remove(tmp_out)
    raise

print(f"Rues agrégées : {len(streets)}")
EOF

printf '%s\n' "$NEW_SHA" > "$HASH_FILE"

if curl -fsS -X POST "http://127.0.0.1:155/api/admin/refresh_static" >/dev/null 2>&1; then
    log "Application notifiée et caches rafraîchis (/api/admin/refresh_static)."
elif run_docker ps --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
    log "Redémarrage du conteneur $CONTAINER_NAME..."
    run_docker restart "$CONTAINER_NAME" >/dev/null
    sleep 10
fi

if [[ -n "${GOTIFY_URL:-}" && -n "${GOTIFY_TOKEN:-}" ]]; then
    curl -fsS -X POST "${GOTIFY_URL%/}/message?token=${GOTIFY_TOKEN}" \
        -H "Content-Type: application/json" \
        -d "{\"title\":\"Tisséo Nano — BAN 31 mise à jour\",\"message\":\"Nouvelle base rues 31 générée (${NEW_SHA:0:12}).\",\"priority\":3}" >/dev/null 2>&1 || true
fi

log "Mise à jour BAN 31 terminée avec succès."