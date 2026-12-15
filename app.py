import json
import os
import pathlib
import urllib.parse
import urllib.request
from urllib.parse import quote as _url_quote
import re
import os
import time
import threading
import requests
import json
import sqlite3
import logging
import csv
import math
from collections import defaultdict, Counter
from flask import Flask, jsonify, render_template, request, send_from_directory, send_file
import unicodedata

def remove_accents(input_str):
    if not input_str:
        return ""
    nfkd_form = unicodedata.normalize('NFKD', input_str)
    return "".join([c for c in nfkd_form if not unicodedata.combining(c)]).lower()

# --- CONFIGURATION VIA VARIABLES D'ENVIRONNEMENT ---
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
TMP_DIR = os.environ.get("TMP_DIR", "/app/tmp")

GTFS_RT_URL = os.environ.get("GTFS_RT_URL", "https://api.tisseo.fr/opendata/gtfsrt/GtfsRt.json")
CACHE_DURATION = int(os.environ.get("CACHE_DURATION", 300))
HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT", 15))

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
FLASK_DEBUG = os.environ.get("FLASK_DEBUG", "False").lower() in ("true", "1", "t")

NEARBY_STOPS_LIMIT = int(os.environ.get("NEARBY_STOPS_LIMIT", 5))
SEARCH_LIMIT = int(os.environ.get("SEARCH_LIMIT", 20))
SCHEDULES_LIMIT = int(os.environ.get("SCHEDULES_LIMIT", 25))
# ---------------------------------------------------

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)

CACHE_FILE = os.path.join(TMP_DIR, "gtfs_cache.json")
DB_FILE = os.path.join(TMP_DIR, "tisseo.db")
STOPS_FILE = os.path.join(DATA_DIR, "stops.txt")
ROUTES_FILE = os.path.join(DATA_DIR, "routes.txt")
TRIPS_FILE = os.path.join(DATA_DIR, "trips.txt")
STOP_TIMES_FILE = os.path.join(DATA_DIR, "stop_times.txt")
COMMUNES_GEOJSON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "communes_31.geojson")

# Configuration No-Log : aucun journal d'accès HTTP, aucune IP ni donnée utilisateur
class _NoClientDataFilter(logging.Filter):
    _BLOCKED_TOKENS = ('"GET ', '"POST ', '"HEAD ', 'lat=', 'lon=', 'stop_schedules', 'search_stops')
    def filter(self, record):
        msg = record.getMessage()
        return not any(tok in msg for tok in self._BLOCKED_TOKENS)

numeric_log_level = getattr(logging, LOG_LEVEL, logging.ERROR)
logging.basicConfig(level=numeric_log_level, format='%(asctime)s - %(message)s')
for _handler in logging.root.handlers:
    _handler.addFilter(_NoClientDataFilter())

_werkzeug_logger = logging.getLogger('werkzeug')
_werkzeug_logger.disabled = True
_werkzeug_logger.propagate = False

logger = logging.getLogger(__name__)
logger.addFilter(_NoClientDataFilter())

app = Flask(__name__)
app.config['TEMPLATES_AUTO_RELOAD'] = True

_rt_update_lock = threading.Lock()
_static_loaded = False

def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.executescript('''
            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY, route_id TEXT, header TEXT, description TEXT, severity INTEGER
            );
            CREATE TABLE IF NOT EXISTS trips (
                trip_id TEXT PRIMARY KEY, route_id TEXT, vehicle_id TEXT, last_stop_name TEXT, direction_id TEXT
            );
            CREATE TABLE IF NOT EXISTS stops (
                trip_id TEXT, stop_sequence INTEGER, stop_id TEXT, arrival_time INTEGER, delay INTEGER,
                FOREIGN KEY(trip_id) REFERENCES trips(trip_id)
            );
            CREATE TABLE IF NOT EXISTS stops_info (
                stop_id TEXT PRIMARY KEY, 
                stop_code TEXT, 
                stop_name TEXT, 
                stop_lat REAL, 
                stop_lon REAL, 
                location_type TEXT, 
                parent_station TEXT, 
                platform_code TEXT, 
                wheelchair_boarding TEXT,
                commune TEXT
            );
            CREATE TABLE IF NOT EXISTS routes_info (
                route_id TEXT PRIMARY KEY,
                agency_id TEXT,
                route_short_name TEXT,
                route_long_name TEXT,
                route_color TEXT,
                route_text_color TEXT,
                route_type INTEGER
            );
            CREATE TABLE IF NOT EXISTS stop_routes (
                stop_id TEXT NOT NULL,
                route_id TEXT NOT NULL,
                PRIMARY KEY (stop_id, route_id)
            );
            CREATE TABLE IF NOT EXISTS trip_directions (
                trip_id TEXT PRIMARY KEY,
                direction_id TEXT,
                trip_headsign TEXT
            );
            CREATE TABLE IF NOT EXISTS stop_route_directions (
                stop_id TEXT NOT NULL,
                route_id TEXT NOT NULL,
                dir_key TEXT NOT NULL,
                headsign TEXT NOT NULL,
                trip_count INTEGER DEFAULT 0,
                PRIMARY KEY (stop_id, route_id, dir_key)
            );
        ''')
        try:
            c.execute("ALTER TABLE trips ADD COLUMN direction_id TEXT")
        except sqlite3.OperationalError:
            pass

def _clean_spaces(name):
    return re.sub(r'\s+', ' ', (name or '')).strip()

def _clean_headsign(headsign, route_short_name=''):
    hs = _clean_spaces(headsign)
    if not hs:
        return ''
    if route_short_name:
        pattern = r'^' + re.escape(route_short_name.strip()) + r'\s*[-:–]\s*'
        hs = re.sub(pattern, '', hs, flags=re.IGNORECASE).strip()
    return hs

def _stop_merge_key(name):
    if not name:
        return ''
    n = re.sub(r'\s+', ' ', remove_accents(name)).strip()
    n = re.sub(r'(?:^|[\s\-])ctre\s+cial(?:$|[\s\-])', ' centrecommercial ', n)
    n = re.sub(r'(?:^|[\s\-])centre\s+commercial(?:$|[\s\-])', ' centrecommercial ', n)
    n = re.sub(r'(?:^|[\s\-])ste(?:$|[\s\-]+)', ' sainte ', n)
    n = re.sub(r'(?:^|[\s\-])st(?=[\s\-]+)', ' saint', n)
    n = re.sub(r'(?:^|[\s\-])ch\.(?=\s|$)', ' chemin ', n)
    n = re.sub(r'(?:^|[\s\-])ch(?=\s+[a-z0-9])', ' chemin ', n)
    n = re.sub(r'(?:^|[\s\-])av\.?(?=\s|$)', ' avenue ', n)
    n = re.sub(r'(?:^|[\s\-])bd\.?(?=\s|$)', ' boulevard ', n)
    n = re.sub(r'(?:^|[\s\-])pl\.?(?=\s|$)', ' place ', n)
    n = re.sub(r'(?:^|[\s\-])imp\.?(?=\s|$)', ' impasse ', n)
    n = re.sub(r'(?:^|[\s\-])lot\.?(?=\s|$)', ' lotissement ', n)
    n = re.sub(r'(?:^|[\s\-])cl\.(?=\s+[a-z0-9])', ' claude ', n)
    n = re.sub(r'(?:^|[\s\-])fac\.?(?=\s|$)', ' faculte ', n)
    n = re.sub(r'(?:^|[\s\-])rgt(?:$|[\s\-]+)', ' regiment ', n)
    n = re.sub(r'\br\.?\s*mat\b', ' regiment du materiel ', n)
    n = re.sub(r'[^a-z0-9. ]+', ' ', n)
    n = re.sub(r'\b(de|du|des|la|le|les|au|aux|l|d)\b', ' ', n)
    return re.sub(r'[^a-z0-9]+', '', n)

def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(dlon/2)**2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def _pick_better_name(names):
    cleaned = [_clean_spaces(n) for n in names if _clean_spaces(n)]
    return max(cleaned, key=lambda n: (1 if any(ord(c)>127 for c in n) else 0, 1 if (' ' in n or '-' in n) else 0, 1 if (any(c.isupper() for c in n) and any(c.islower() for c in n)) else 0, len(n), n))

def _pick_canonical_id(stop_ids):
    for sid in stop_ids:
        if sid.startswith('stop_area:'):
            return sid
    cleaned = [sid.replace('stop_point:', '') for sid in stop_ids]
    return sorted(cleaned, key=len)[0]

def merge_similar_stops(conn, max_distance_km=0.5):
    cur = conn.cursor()
    cur.execute('CREATE TABLE IF NOT EXISTS stop_merges (raw_stop_id TEXT PRIMARY KEY, canonical_stop_id TEXT, canonical_stop_name TEXT, distance_km REAL, merged_at INTEGER)')
    cur.execute('DELETE FROM stop_merges')

    raw_rows = cur.execute(
        "SELECT stop_id, stop_name, stop_lat, stop_lon, parent_station FROM stops_info WHERE stop_name IS NOT NULL AND TRIM(stop_name)!=''"
    ).fetchall()

    child_coords = defaultdict(list)
    for sid, _, lat_r, lon_r, parent_r in raw_rows:
        p_id = (parent_r or '').strip()
        if not p_id:
            continue
        try:
            if lat_r not in (None, '') and lon_r not in (None, ''):
                child_coords[p_id].append((float(lat_r), float(lon_r)))
        except (ValueError, TypeError):
            pass

    rows = []
    for sid, sname, lat_r, lon_r, parent_r in raw_rows:
        try:
            lat = float(lat_r) if lat_r not in (None, '') else None
            lon = float(lon_r) if lon_r not in (None, '') else None
        except (ValueError, TypeError):
            lat = lon = None
        if (lat is None or lon is None) and sid in child_coords:
            pts = child_coords[sid]
            lat = sum(x[0] for x in pts) / len(pts)
            lon = sum(x[1] for x in pts) / len(pts)
        rows.append((sid, sname, lat, lon, (parent_r or '').strip()))

    by_key = {}
    for sid, sname, lat, lon, parent_id in rows:
        k = _stop_merge_key(sname)
        if not k:
            continue
        by_key.setdefault(k, []).append((sid, sname.strip(), lat, lon, parent_id))

    now_ts = int(time.time())
    merged_cnt = 0
    for _, items in by_key.items():
        if len({x[1] for x in items}) <= 1:
            continue
        clusters = []
        for item in items:
            placed = False
            for cl in clusters:
                anc = cl[0][0]
                same_station = (
                    (item[4] and (item[4] == anc[0] or item[4] == anc[4]))
                    or (anc[4] and anc[4] == item[0])
                )
                if same_station:
                    cl.append((item, 0.0))
                    placed = True
                    break
                if anc[2] is not None and anc[3] is not None and item[2] is not None and item[3] is not None:
                    d = _haversine_km(anc[2], anc[3], item[2], item[3])
                    if d <= max_distance_km:
                        cl.append((item, round(d, 4)))
                        placed = True
                        break
            if not placed:
                clusters.append([(item, 0.0)])
        for cl in clusters:
            members = [c[0] for c in cl]
            if len({m[1] for m in members}) <= 1:
                continue
            canon_name = _pick_better_name([m[1] for m in members])
            canon_id = _pick_canonical_id([m[0] for m in members])
            for m, dist_km in cl:
                cur.execute('UPDATE stops_info SET stop_name = ? WHERE stop_id = ?', (canon_name, m[0]))
                if m[1] != canon_name:
                    cur.execute(
                        'INSERT OR REPLACE INTO stop_merges (raw_stop_id, canonical_stop_id, canonical_stop_name, distance_km, merged_at) VALUES (?, ?, ?, ?, ?)',
                        (m[0], canon_id, canon_name, dist_km, now_ts)
                    )
                    merged_cnt += 1

    init_stops = []
    full_stops = []
    for sid, sname, lat, lon, _ in rows:
        nn = re.sub(r"\s+", " ", remove_accents(sname)).strip()
        m = re.match(r"^([a-z])\.(?:\s*([a-z])\.)?\s+(.+)$", nn)
        if m:
            inits = m.group(1) + (m.group(2) or "")
            rest = re.sub(r"[\s.-]+", "", m.group(3))
            init_stops.append((sid, sname.strip(), lat, lon, inits, rest))
        else:
            parts = re.split(r"[\s-]+", nn)
            full_stops.append((sid, sname.strip(), lat, lon, parts))
    for isid, iname, ilat, ilon, inits, irest in init_stops:
        if ilat is None or ilon is None:
            continue
        n_i = len(inits)
        for fsid, fname, flat, flon, fparts in full_stops:
            if flat is None or flon is None or len(fparts) <= n_i:
                continue
            if "".join(w[0] for w in fparts[:n_i] if w) == inits and "".join(fparts[n_i:]) == irest:
                d = _haversine_km(ilat, ilon, flat, flon)
                if d <= max_distance_km:
                    canon = cur.execute("SELECT canonical_stop_id,canonical_stop_name FROM stop_merges WHERE raw_stop_id=?", (fsid,)).fetchone()
                    csid, cname = canon if canon else (fsid, fname)
                    cur.execute(
                        "INSERT OR REPLACE INTO stop_merges (raw_stop_id,canonical_stop_id,canonical_stop_name,distance_km,merged_at) VALUES (?,?,?,?,?)",
                        (isid, csid, cname, round(d, 4), now_ts)
                    )
                    merged_cnt += 1

    conn.commit()
    for sid, sname in cur.execute("SELECT stop_id, stop_name FROM stops_info WHERE stop_name IS NOT NULL").fetchall():
        cleaned_s = _clean_spaces(sname)
        if cleaned_s != sname:
            cur.execute("UPDATE stops_info SET stop_name = ? WHERE stop_id = ?", (cleaned_s, sid))
    conn.commit()
    logger.info(f'Fusion des arrets terminee ({merged_cnt} variantes enregistrees dans stop_merges).')

def load_stop_routes(conn):
    if not (os.path.exists(TRIPS_FILE) and os.path.exists(STOP_TIMES_FILE)):
        return

    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stop_routes (
            stop_id TEXT NOT NULL,
            route_id TEXT NOT NULL,
            PRIMARY KEY (stop_id, route_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trip_directions (
            trip_id TEXT PRIMARY KEY,
            direction_id TEXT,
            trip_headsign TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stop_route_directions (
            stop_id TEXT NOT NULL,
            route_id TEXT NOT NULL,
            dir_key TEXT NOT NULL,
            headsign TEXT NOT NULL,
            trip_count INTEGER DEFAULT 0,
            PRIMARY KEY (stop_id, route_id, dir_key)
        )
    """)

    logger.info("▶ Calcul des lignes et directions desservant chaque arrêt (trips.txt + stop_times.txt)...")
    try:
        route_short_names = {}
        for rid, rshort in cur.execute("SELECT route_id, route_short_name FROM routes_info"):
            if rid:
                route_short_names[rid] = (rshort or '').strip()

        stop_names = {}
        for sid, sname in cur.execute("SELECT stop_id, stop_name FROM stops_info"):
            if sid and sname:
                stop_names[sid] = sname.strip()

        trip_meta = {}
        with open(TRIPS_FILE, mode='r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                tid = (row.get('trip_id') or '').strip()
                rid = (row.get('route_id') or '').strip()
                did = (row.get('direction_id') or '').strip()
                hs = _clean_headsign(row.get('trip_headsign') or '', route_short_names.get(rid, ''))
                if tid and rid:
                    trip_meta[tid] = (rid, did, hs)

        stop_to_routes = defaultdict(set)
        raw_dir_counts = defaultdict(Counter)
        trip_last_stop = {}

        with open(STOP_TIMES_FILE, mode='r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                tid = (row.get('trip_id') or '').strip()
                sid = (row.get('stop_id') or '').strip()
                meta = trip_meta.get(tid)
                if not (sid and meta):
                    continue
                rid, did, hs = meta
                stop_to_routes[sid].add(rid)
                try:
                    seq = int(row.get('stop_sequence') or 0)
                except ValueError:
                    seq = 0
                prev = trip_last_stop.get(tid)
                if prev is None or seq >= prev[0]:
                    trip_last_stop[tid] = (seq, sid)
                raw_dir_counts[(sid, rid)][(did, hs)] += 1

        # Compléter les headsigns vides avec le nom du terminus de la course
        trip_dirs_rows = []
        for tid, (rid, did, hs) in trip_meta.items():
            if not hs and tid in trip_last_stop:
                hs = stop_names.get(trip_last_stop[tid][1], '')
            trip_dirs_rows.append((tid, did, hs))

        # Construire jusqu'à 2 directions canoniques par (stop_id, route_id)
        stop_route_dirs = defaultdict(dict)  # (stop_id, route_id) -> {dir_key: [headsign, count]}
        for (sid, rid), counts in raw_dir_counts.items():
            by_did = defaultdict(Counter)
            by_hs = Counter()
            for (did, hs), cnt in counts.items():
                label = hs or 'Direction'
                if did != '':
                    by_did[did][label] += cnt
                else:
                    by_hs[label] += cnt

            if by_did:
                for did in sorted(by_did.keys())[:2]:
                    best_label, total_cnt = by_did[did].most_common(1)[0]
                    stop_route_dirs[(sid, rid)][did] = [best_label, sum(by_did[did].values())]
            elif by_hs:
                top_two = sorted(by_hs.most_common(2), key=lambda x: x[0])
                for idx, (label, cnt) in enumerate(top_two):
                    stop_route_dirs[(sid, rid)][str(idx)] = [label, cnt]

        # Propagation vers parent_station (ex: stop_point:SP_xxx -> stop_area:SA_yyy)
        parent_map = {}
        for stop_id, parent_station in cur.execute(
            "SELECT stop_id, parent_station FROM stops_info WHERE parent_station IS NOT NULL AND TRIM(parent_station) != ''"
        ):
            parent_map[stop_id] = parent_station.strip()

        def _merge_dir_dict(target_dict, source_dict):
            for dkey, (lbl, cnt) in source_dict.items():
                if dkey not in target_dict or cnt > target_dict[dkey][1]:
                    target_dict[dkey] = [lbl, cnt]

        for stop_id, routes in list(stop_to_routes.items()):
            parent = parent_map.get(stop_id)
            if parent:
                stop_to_routes[parent].update(routes)
                for rid in routes:
                    src_d = stop_route_dirs.get((stop_id, rid))
                    if src_d:
                        _merge_dir_dict(stop_route_dirs[(parent, rid)], src_d)

        # Propagation bidirectionnelle via stop_merges
        has_merges = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_merges'"
        ).fetchone()
        if has_merges:
            merges = cur.execute("SELECT raw_stop_id, canonical_stop_id FROM stop_merges").fetchall()
            for raw_id, canon_id in merges:
                if not raw_id or not canon_id:
                    continue
                combined = stop_to_routes.get(raw_id, set()) | stop_to_routes.get(canon_id, set())
                if combined:
                    stop_to_routes[raw_id].update(combined)
                    stop_to_routes[canon_id].update(combined)
                    for rid in combined:
                        merged_d = {}
                        _merge_dir_dict(merged_d, stop_route_dirs.get((raw_id, rid), {}))
                        _merge_dir_dict(merged_d, stop_route_dirs.get((canon_id, rid), {}))
                        if merged_d:
                            stop_route_dirs[(raw_id, rid)] = {k: list(v) for k, v in merged_d.items()}
                            stop_route_dirs[(canon_id, rid)] = {k: list(v) for k, v in merged_d.items()}

        rows_to_insert = [
            (stop_id, route_id)
            for stop_id, routes in stop_to_routes.items()
            for route_id in routes
        ]
        dir_rows_to_insert = [
            (stop_id, route_id, dkey, val[0], val[1])
            for (stop_id, route_id), dmap in stop_route_dirs.items()
            for dkey, val in dmap.items()
        ]

        cur.execute("DELETE FROM stop_routes")
        cur.executemany(
            "INSERT OR IGNORE INTO stop_routes (stop_id, route_id) VALUES (?, ?)",
            rows_to_insert
        )
        cur.execute("DELETE FROM trip_directions")
        cur.executemany(
            "INSERT OR REPLACE INTO trip_directions (trip_id, direction_id, trip_headsign) VALUES (?, ?, ?)",
            trip_dirs_rows
        )
        cur.execute("DELETE FROM stop_route_directions")
        cur.executemany(
            "INSERT OR REPLACE INTO stop_route_directions (stop_id, route_id, dir_key, headsign, trip_count) VALUES (?, ?, ?, ?, ?)",
            dir_rows_to_insert
        )
        conn.commit()
        logger.info(f"✔ Associations arrêt -> lignes ({len(rows_to_insert)}) et directions ({len(dir_rows_to_insert)}) enregistrées.")
    except Exception as e:
        logger.error(f"Erreur lors du chargement de stop_routes : {e}")

def _point_in_ring(lon, lat, ring):
    inside = False
    n = len(ring)
    if n < 3:
        return False
    x1, y1 = ring[0][0], ring[0][1]
    for i in range(1, n + 1):
        x2, y2 = ring[i % n][0], ring[i % n][1]
        if ((y1 > lat) != (y2 > lat)) and (lon < (x2 - x1) * (lat - y1) / ((y2 - y1) or 1e-15) + x1):
            inside = not inside
        x1, y1 = x2, y2
    return inside

def _build_commune_resolver():
    if not os.path.exists(COMMUNES_GEOJSON_FILE):
        return lambda lat, lon: ""
    try:
        with open(COMMUNES_GEOJSON_FILE, encoding="utf-8") as f:
            gj = json.load(f)
    except Exception as e:
        logger.warning(f"Impossible de charger {COMMUNES_GEOJSON_FILE} : {e}")
        return lambda lat, lon: ""

    entries = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        name = (props.get("nom") or props.get("name") or "").strip()
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if not name or not coords:
            continue
        polys = [coords] if gtype == "Polygon" else (coords if gtype == "MultiPolygon" else [])
        for poly in polys:
            if not poly or not poly[0]:
                continue
            outer = poly[0]
            holes = poly[1:]
            lons = [pt[0] for pt in outer]
            lats = [pt[1] for pt in outer]
            entries.append((min(lons), min(lats), max(lons), max(lats), outer, holes, name))

    def resolve(lat_raw, lon_raw):
        try:
            lat = float(lat_raw)
            lon = float(lon_raw)
        except (ValueError, TypeError):
            return ""
        for min_x, min_y, max_x, max_y, outer, holes, name in entries:
            if min_x <= lon <= max_x and min_y <= lat <= max_y:
                if _point_in_ring(lon, lat, outer) and not any(_point_in_ring(lon, lat, h) for h in holes):
                    return name
        return ""

    return resolve

def load_static_data():
    set_startup_progress(35, "Ingestion GTFS en cours...")
    global DATA_READY
    DATA_READY = False
    set_startup_progress(35, "Chargement des données GTFS...")
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM stops_info")
        if cur.fetchone()[0] == 0 and os.path.exists(STOPS_FILE):
            logger.info("▶ Ingestion des stops depuis stops.txt...")
            try:
                resolve_commune = _build_commune_resolver()
                with open(STOPS_FILE, mode='r', encoding='utf-8-sig') as f:
                    reader = csv.DictReader(f)
                    stops_data = [(
                        row.get('stop_id', ''),
                        row.get('stop_code', ''),
                        row.get('stop_name', ''),
                        row.get('stop_lat', ''),
                        row.get('stop_lon', ''),
                        row.get('location_type', ''),
                        row.get('parent_station', ''),
                        row.get('platform_code', ''),
                        row.get('wheelchair_boarding', ''),
                        resolve_commune(row.get('stop_lat', ''), row.get('stop_lon', ''))
                    ) for row in reader]
                    cur.executemany("""
                        INSERT OR REPLACE INTO stops_info 
                        (stop_id, stop_code, stop_name, stop_lat, stop_lon, location_type, parent_station, platform_code, wheelchair_boarding, commune)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, stops_data)
                conn.commit()
                logger.info("✔ Ingestion des stops terminée !")
            except Exception as e:
                logger.error(f"Erreur lors de l'ingestion de stops.txt : {e}")

        cur.execute("SELECT count(*) FROM routes_info")
        if cur.fetchone()[0] == 0 and os.path.exists(ROUTES_FILE):
            logger.info("▶ Ingestion des routes depuis routes.txt...")
            try:
                with open(ROUTES_FILE, mode='r', encoding='utf-8-sig') as f:
                    reader = csv.DictReader(f)
                    routes_data = [(
                        row.get('route_id', ''),
                        row.get('agency_id', ''),
                        row.get('route_short_name', ''),
                        row.get('route_long_name', ''),
                        row.get('route_color', ''),
                        row.get('route_text_color', ''),
                        row.get('route_type', '')
                    ) for row in reader]
                    cur.executemany("""
                        INSERT OR REPLACE INTO routes_info 
                        (route_id, agency_id, route_short_name, route_long_name, route_color, route_text_color, route_type)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, routes_data)
                conn.commit()
                logger.info("✔ Ingestion des routes terminée !")
            except Exception as e:
                logger.error(f"Erreur lors de l'ingestion de routes.txt : {e}")

    with sqlite3.connect(DB_FILE) as merge_conn:
        merge_similar_stops(merge_conn, max_distance_km=0.5)

    with sqlite3.connect(DB_FILE) as sr_conn:
        cur = sr_conn.cursor()
        cur.execute("SELECT count(*) FROM stop_routes")
        sr_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM stop_route_directions")
        srd_count = cur.fetchone()[0]
        if sr_count == 0 or srd_count == 0:
            load_stop_routes(sr_conn)

def _parse_gtfs_rt_payload(conn, data):
    c = conn.cursor()
    parsed_alerts = []
    parsed_trips = []
    parsed_stops = []

    if not isinstance(data, dict):
        return parsed_alerts, parsed_trips, parsed_stops

    entities = data.get('entity')
    if not isinstance(entities, list):
        return parsed_alerts, parsed_trips, parsed_stops

    seen_alert_ids = set()
    seen_trip_ids = set()

    for entity in entities:
        if not isinstance(entity, dict):
            continue

        if 'alert' in entity and isinstance(entity['alert'], dict):
            alert = entity['alert']
            aid = str(entity.get('id') or '').strip()
            if not aid or aid in seen_alert_ids:
                continue
            seen_alert_ids.add(aid)
            informed = alert.get('informed_entity') or [{}]
            first_inf = informed[0] if isinstance(informed, list) and informed and isinstance(informed[0], dict) else {}
            route_id = str(first_inf.get('route_id') or 'Global')
            hdr_trans = (alert.get('header_text') or {}).get('translation') or [{}]
            desc_trans = (alert.get('description_text') or {}).get('translation') or [{}]
            header = str((hdr_trans[0] if isinstance(hdr_trans, list) and hdr_trans else {}).get('text') or 'Info')
            desc = str((desc_trans[0] if isinstance(desc_trans, list) and desc_trans else {}).get('text') or '')
            severity = alert.get('severity_level', 0)
            parsed_alerts.append((aid, route_id, header, desc, severity))

        elif 'trip_update' in entity and isinstance(entity['trip_update'], dict):
            tu = entity['trip_update']
            trip_info = tu.get('trip') if isinstance(tu.get('trip'), dict) else {}
            trip_id = str(trip_info.get('trip_id') or '').strip()
            if not trip_id or trip_id in seen_trip_ids:
                continue
            seen_trip_ids.add(trip_id)

            route_id = str(trip_info.get('route_id') or 'Inconnue')
            vehicle_obj = tu.get('vehicle') if isinstance(tu.get('vehicle'), dict) else {}
            vehicle_id = str(vehicle_obj.get('id') or 'Inconnu')
            rt_dir = trip_info.get('direction_id')
            direction_id = str(rt_dir).strip() if rt_dir is not None and str(rt_dir).strip() != '' else ''
            if not direction_id:
                res_dir = c.execute("SELECT direction_id FROM trip_directions WHERE trip_id = ?", (trip_id,)).fetchone()
                if res_dir and res_dir[0] is not None:
                    direction_id = str(res_dir[0]).strip()

            raw_updates = tu.get('stop_time_update')
            stop_updates = raw_updates if isinstance(raw_updates, list) else []
            last_stop_id = ''
            if stop_updates and isinstance(stop_updates[-1], dict):
                last_stop_id = str(stop_updates[-1].get('stop_id') or '')

            last_stop_name = "Terminus inconnu"
            if last_stop_id:
                res = c.execute("SELECT stop_name FROM stops_info WHERE stop_id = ?", (last_stop_id,)).fetchone()
                if res and res[0]:
                    last_stop_name = res[0]

            parsed_trips.append((trip_id, route_id, vehicle_id, last_stop_name, direction_id))

            for stop in stop_updates:
                if not isinstance(stop, dict):
                    continue
                stop_id = str(stop.get('stop_id') or '')
                if not stop_id:
                    continue
                arr_obj = stop.get('arrival') if isinstance(stop.get('arrival'), dict) else {}
                arr_time = arr_obj.get('time', 0)
                delay = arr_obj.get('delay', 0)
                stop_seq = stop.get('stop_sequence', 0)
                parsed_stops.append((trip_id, stop_seq, stop_id, arr_time, delay))

    return parsed_alerts, parsed_trips, parsed_stops

def populate_rt_db(data):
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        parsed_alerts, parsed_trips, parsed_stops = _parse_gtfs_rt_payload(conn, data)

        existing_alerts_count = c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        existing_trips_count = c.execute("SELECT COUNT(*) FROM trips").fetchone()[0]

        if not parsed_alerts and not parsed_trips:
            raise ValueError("Flux GTFS-RT vide ou sans entités exploitables (conservation des données existantes).")

        c.execute("BEGIN IMMEDIATE")
        try:
            if parsed_alerts:
                c.execute("DELETE FROM alerts")
                c.executemany("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?, ?, ?)", parsed_alerts)
            elif existing_alerts_count > 0:
                logger.warning(f"Flux RT sans alertes ({existing_alerts_count} alertes en base conservées).")

            if parsed_trips:
                c.execute("DELETE FROM trips")
                c.execute("DELETE FROM stops")
                c.executemany(
                    "INSERT OR REPLACE INTO trips (trip_id, route_id, vehicle_id, last_stop_name, direction_id) VALUES (?, ?, ?, ?, ?)",
                    parsed_trips
                )
                if parsed_stops:
                    c.executemany("INSERT INTO stops VALUES (?, ?, ?, ?, ?)", parsed_stops)
            elif existing_trips_count > 0:
                logger.warning(f"Flux RT sans courses ({existing_trips_count} courses en base conservées).")

            conn.commit()
        except Exception:
            conn.rollback()
            raise

def _fetch_gtfs_rt_with_retry(attempts=3):
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(GTFS_RT_URL, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not isinstance(payload.get('entity'), list):
                raise ValueError("Structure JSON GTFS-RT invalide")
            return payload
        except Exception as e:
            last_err = e
            if attempt < attempts:
                delay = 1.5 * attempt
                logger.warning(f"Tentative GTFS-RT {attempt}/{attempts} échouée ({e}), nouvel essai dans {delay:.1f}s...")
                time.sleep(delay)
    raise last_err

def _load_cached_gtfs_rt():
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE, 'r', encoding='utf-8') as f:
            payload = json.load(f)
        if isinstance(payload, dict) and isinstance(payload.get('entity'), list) and payload['entity']:
            return payload
    except Exception as e:
        logger.warning(f"Cache GTFS-RT illisible : {e}")
    return None

def check_and_update_data():
    with _rt_update_lock:
        init_db()
        load_static_data()

        current_time = time.time()
        cache_fresh = os.path.exists(CACHE_FILE) and (current_time - os.path.getmtime(CACHE_FILE) < CACHE_DURATION)

        with sqlite3.connect(DB_FILE) as conn:
            db_has_rt = (
                conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] > 0
                or conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] > 0
            )

        if cache_fresh and db_has_rt:
            return

        logger.info("▶ Récupération temps réel en cours...")
        data = None
        from_cache = False

        try:
            data = _fetch_gtfs_rt_with_retry(attempts=3)
            tmp_cache = f"{CACHE_FILE}.tmp"
            with open(tmp_cache, 'w', encoding='utf-8') as f:
                json.dump(data, f)
            os.replace(tmp_cache, CACHE_FILE)
        except Exception as e:
            logger.error(f"Erreur de téléchargement GTFS-RT : {e}")
            cached = _load_cached_gtfs_rt()
            if cached is not None and not db_has_rt:
                logger.warning("Repli sur le cache local GTFS-RT pour restaurer les données.")
                data = cached
                from_cache = True
            else:
                return

        try:
            populate_rt_db(data)
            if not from_cache:
                try:
                    os.utime(CACHE_FILE, None)
                except OSError:
                    pass
            logger.info("✔ Flux Temps Réel mis à jour.")
        except Exception as e:
            logger.error(f"Erreur d'ingestion temps réel : {e}")

@app.before_request
def before_request():
    global _static_loaded
    if not _static_loaded:
        with _rt_update_lock:
            if not _static_loaded:
                init_db()
                load_static_data()
                _static_loaded = True
    now = time.time()
    if not os.path.exists(CACHE_FILE) or (now - os.path.getmtime(CACHE_FILE) >= CACHE_DURATION):
        check_and_update_data()

def query_db(query, args=(), one=False):
    with sqlite3.connect(DB_FILE) as conn:
        conn.create_function("NO_ACCENT", 1, remove_accents)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor().execute(query, args)
        rv = cur.fetchall()
        return (rv[0] if rv else None) if one else rv

def _parse_stop_coords(lat_raw, lon_raw):
    try:
        if lat_raw not in (None, '') and lon_raw not in (None, ''):
            return float(lat_raw), float(lon_raw)
    except (ValueError, TypeError):
        pass
    return None

def _resolve_stop_group_ids(stop_id):
    full_stop_id = f"stop_point:{stop_id}" if not stop_id.startswith('stop_point:') else stop_id
    area_stop_id = f"stop_area:{stop_id}" if not stop_id.startswith('stop_area:') else stop_id

    stop_info = query_db("""
        SELECT stop_id, stop_name, stop_lat, stop_lon, location_type, parent_station
        FROM stops_info
        WHERE stop_id IN (?, ?, ?)
           OR REPLACE(REPLACE(stop_id, 'stop_point:', ''), 'stop_area:', '') = ?
        LIMIT 1
    """, (full_stop_id, area_stop_id, stop_id, stop_id), one=True)

    candidate_ids = []
    if stop_info:
        target_id = stop_info['stop_id']
        stop_name = (stop_info['stop_name'] or '').strip()
        parent_id = (stop_info['parent_station'] or '').strip()
        group_parent = target_id if str(stop_info['location_type']) == '1' else parent_id
        ref_coords = _parse_stop_coords(stop_info['stop_lat'], stop_info['stop_lon'])

        if ref_coords is None and group_parent:
            p_row = query_db(
                "SELECT stop_lat, stop_lon FROM stops_info WHERE stop_id = ? LIMIT 1",
                (group_parent,),
                one=True
            )
            if p_row:
                ref_coords = _parse_stop_coords(p_row['stop_lat'], p_row['stop_lon'])

        matched_stops = query_db("""
            SELECT stop_id, stop_lat, stop_lon, parent_station FROM stops_info
            WHERE stop_id = ?
               OR (? != '' AND (stop_id = ? OR parent_station = ?))
               OR (? != '' AND LOWER(TRIM(stop_name)) = LOWER(?))
               OR (? != '' AND parent_station IN (
                   SELECT stop_id FROM stops_info WHERE LOWER(TRIM(stop_name)) = LOWER(?)
               ))
        """, (
            target_id,
            group_parent, group_parent, group_parent,
            stop_name, stop_name,
            stop_name, stop_name,
        ))

        for r in matched_stops:
            sid = r['stop_id']
            if not sid:
                continue
            r_parent = (r['parent_station'] or '').strip()
            same_station = (
                sid == target_id
                or (group_parent != '' and (sid == group_parent or r_parent == group_parent))
            )
            if same_station:
                candidate_ids.append(sid)
                continue

            if ref_coords is not None:
                cand_coords = _parse_stop_coords(r['stop_lat'], r['stop_lon'])
                if cand_coords is not None and _haversine_km(ref_coords[0], ref_coords[1], cand_coords[0], cand_coords[1]) <= 0.5:
                    candidate_ids.append(sid)

        if target_id and target_id not in candidate_ids:
            candidate_ids.insert(0, target_id)
    else:
        matched_fallback = query_db("""
            SELECT stop_id FROM stops_info
            WHERE stop_id IN (?, ?) OR REPLACE(stop_id, 'stop_point:', '') = ?
        """, (full_stop_id, area_stop_id, stop_id))
        candidate_ids = [r['stop_id'] for r in matched_fallback if r['stop_id']]
        for fallback_id in (full_stop_id, area_stop_id, stop_id):
            if fallback_id and fallback_id not in candidate_ids:
                candidate_ids.append(fallback_id)

    merged_set = set(candidate_ids)
    try:
        has_merges = query_db(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_merges'",
            one=True
        )
        if has_merges and merged_set:
            merges = query_db("SELECT raw_stop_id, canonical_stop_id FROM stop_merges")
            frontier = set(merged_set)
            while frontier:
                next_frontier = set()
                for m in merges:
                    raw_id = m['raw_stop_id']
                    canon_id = m['canonical_stop_id']
                    if raw_id in frontier and canon_id and canon_id not in merged_set:
                        merged_set.add(canon_id)
                        next_frontier.add(canon_id)
                    if canon_id in frontier and raw_id and raw_id not in merged_set:
                        merged_set.add(raw_id)
                        next_frontier.add(raw_id)
                frontier = next_frontier
    except Exception as e:
        logger.warning(f"Lecture stop_merges ignoree dans _resolve_stop_group_ids: {e}")

    return list(dict.fromkeys(candidate_ids + sorted(merged_set)))

def get_routes_for_stop(stop_id):
    all_stop_ids = _resolve_stop_group_ids(stop_id)
    if not all_stop_ids:
        return []
    placeholders = ','.join(['?'] * len(all_stop_ids))
    rows = query_db(f"""
        SELECT DISTINCT
               sr.route_id,
               COALESCE(r.route_short_name, REPLACE(sr.route_id, 'line:', '')) as route_short_name,
               COALESCE(r.route_long_name, '') as route_long_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color,
               COALESCE(r.route_type, 3) as route_type
        FROM stop_routes sr
        LEFT JOIN routes_info r ON sr.route_id = r.route_id
        WHERE sr.stop_id IN ({placeholders})
        ORDER BY route_type, CAST(route_short_name AS INTEGER), route_short_name
    """, tuple(all_stop_ids))

    dir_rows = query_db(f"""
        SELECT route_id, dir_key, headsign, SUM(trip_count) as total_trips
        FROM stop_route_directions
        WHERE stop_id IN ({placeholders})
        GROUP BY route_id, dir_key, headsign
        ORDER BY route_id, dir_key, total_trips DESC
    """, tuple(all_stop_ids))

    dirs_by_route = defaultdict(list)
    seen_route_dir = set()
    for dr in dir_rows:
        key = (dr['route_id'], dr['dir_key'])
        if key in seen_route_dir:
            continue
        seen_route_dir.add(key)
        dirs_by_route[dr['route_id']].append({
            'dir_key': dr['dir_key'],
            'label': dr['headsign']
        })

    result = []
    for ix in rows:
        item = dict(ix)
        item['directions'] = dirs_by_route.get(item['route_id'], [])[:2]
        result.append(item)
    return result

def get_server_updated_at():
    for path in (CACHE_FILE, DB_FILE):
        try:
            if os.path.exists(path):
                return int(os.path.getmtime(path))
        except OSError:
            pass
    return int(time.time())

@app.after_request
def add_server_timestamp_header(response):
    if request.path.startswith('/api/'):
        response.headers['X-Data-Updated-At'] = str(get_server_updated_at())
        if request.path != '/api/stops_geo':
            response.headers['Cache-Control'] = 'no-store'
    return response

# --- ROUTES HTML ---


STARTUP_PROGRESS = 15
STARTUP_STAGE = "Initialisation du serveur..."
DATA_READY = False

def set_startup_progress(pct, stage=None):
    global STARTUP_PROGRESS, STARTUP_STAGE, DATA_READY
    STARTUP_PROGRESS = max(0, min(100, int(pct)))
    if stage:
        STARTUP_STAGE = stage
    if STARTUP_PROGRESS >= 100:
        DATA_READY = True

def is_data_ready():
    return bool(DATA_READY)


@app.route("/api/status")
def api_status():
    ready = is_data_ready()
    pct = 100 if ready else max(15, min(92, STARTUP_PROGRESS))
    return jsonify({
        "ready": ready,
        "progress": pct,
        "stage": "Données prêtes" if ready else STARTUP_STAGE,
        "updated_at": get_server_updated_at()
    })

@app.route('/')
def index():
    return render_template('index.html', server_updated_at=get_server_updated_at(), data_ready=is_data_ready(), gotify_enabled=GOTIFY_VALID)

@app.route('/display/<path:stop_id>')
def display_stop(stop_id):
    full_stop_id = f"stop_point:{stop_id}" if not stop_id.startswith('stop_point:') else stop_id
    stop_info = query_db("SELECT stop_name FROM stops_info WHERE stop_id = ? OR REPLACE(stop_id, 'stop_point:', '') = ?", 
                         (full_stop_id, stop_id), one=True)
    stop_name = stop_info['stop_name'] if stop_info else f"Arrêt {stop_id}"
    clean_id = stop_id.replace('stop_point:', '')
    return render_template('display.html', stop_id=clean_id, stop_name=stop_name, server_updated_at=get_server_updated_at())

@app.route('/style.css')
def serve_css():
    return render_template('style.css'), 200, {'Content-Type': 'text/css'}

# --- ROUTES PWA ---

@app.route('/manifest.json')
def serve_manifest():
    return send_from_directory('.', 'manifest.json', mimetype='application/manifest+json')

@app.route('/logo.png')
def serve_logo():
    return send_from_directory('.', 'logo.png', mimetype='image/png')

@app.route('/og.png')
def serve_og():
    return send_from_directory('.', 'og.png', mimetype='image/png')

@app.route('/sw.js')
def serve_sw():
    return send_from_directory('.', 'sw.js', mimetype='application/javascript')

@app.route('/script.js')
def serve_script():
    return send_from_directory('.', 'script.js', mimetype='application/javascript')

_stops_geo_cache = None

def _build_stops_geo_payload():
    route_rows = query_db("""
        SELECT DISTINCT
               sr.route_id,
               COALESCE(r.route_short_name, REPLACE(sr.route_id, 'line:', '')) as route_short_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color,
               COALESCE(r.route_type, 3) as route_type
        FROM stop_routes sr
        LEFT JOIN routes_info r ON sr.route_id = r.route_id
        ORDER BY route_type, CAST(route_short_name AS INTEGER), route_short_name
    """)

    routes_list = []
    badge_to_idx = {}
    route_id_to_idx = {}
    for r in route_rows:
        sig = (r['route_short_name'], r['route_color'], r['route_text_color'])
        idx = badge_to_idx.get(sig)
        if idx is None:
            idx = len(routes_list)
            badge_to_idx[sig] = idx
            routes_list.append([r['route_short_name'], r['route_color'], r['route_text_color']])
        route_id_to_idx[r['route_id']] = idx

    sr_map = defaultdict(set)
    for row in query_db("SELECT stop_id, route_id FROM stop_routes"):
        idx = route_id_to_idx.get(row['route_id'])
        if idx is not None:
            sr_map[row['stop_id']].add(idx)

    stops_rows = query_db("""
        SELECT stop_id, stop_name, stop_lat, stop_lon, parent_station
        FROM stops_info
        WHERE stop_lat IS NOT NULL AND stop_lat != ''
          AND stop_lon IS NOT NULL AND stop_lon != ''
          AND stop_name IS NOT NULL AND TRIM(stop_name) != ''
    """)

    by_name = defaultdict(list)
    for s in stops_rows:
        try:
            lat = float(s['stop_lat'])
            lon = float(s['stop_lon'])
        except (ValueError, TypeError):
            continue
        sid = s['stop_id']
        parent = (s['parent_station'] or '').strip()
        r_indices = set(sr_map.get(sid, set()))
        if parent:
            r_indices.update(sr_map.get(parent, set()))
        by_name[s['stop_name'].strip()].append((sid, parent, lat, lon, r_indices))

    stops_list = []
    for name, items in by_name.items():
        clusters = []
        for item in items:
            placed = False
            for cl in clusters:
                if _haversine_km(cl[0][2], cl[0][3], item[2], item[3]) <= 0.5:
                    cl.append(item)
                    placed = True
                    break
            if not placed:
                clusters.append([item])

        for cl in clusters:
            merged_routes = set()
            for _, _, _, _, r_set in cl:
                merged_routes.update(r_set)
            if sr_map and not merged_routes:
                continue

            avg_lat = round(sum(x[2] for x in cl) / len(cl), 5)
            avg_lon = round(sum(x[3] for x in cl) / len(cl), 5)

            canon_id = None
            for sid, parent, _, _, _ in cl:
                if parent.startswith('stop_area:'):
                    canon_id = parent
                    break
                if sid.startswith('stop_area:'):
                    canon_id = sid
                    break
            if not canon_id:
                canon_id = sorted([x[0].replace('stop_point:', '') for x in cl], key=len)[0]

            stops_list.append([canon_id, name, avg_lat, avg_lon, sorted(merged_routes)])

    return {'r': routes_list, 's': stops_list}

@app.route('/api/stops_geo')
def get_stops_geo():
    global _stops_geo_cache
    if _stops_geo_cache is None:
        _stops_geo_cache = _build_stops_geo_payload()
    resp = jsonify(_stops_geo_cache)
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp

# --- API ---

@app.route('/api/alerts')
def get_alerts():
    alerts = query_db("""
        SELECT a.route_id, 
               COALESCE(r.route_short_name, REPLACE(a.route_id, 'line:', '')) as route_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color,
               a.header, a.description, a.severity 
        FROM alerts a
        LEFT JOIN routes_info r ON a.route_id = r.route_id
        ORDER BY a.severity DESC
    """)
    return jsonify([dict(ix) for ix in alerts])

@app.route('/api/routes')
def get_routes():
    routes = query_db("""
        SELECT DISTINCT t.route_id, 
               COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) as route_short_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color
        FROM trips t
        LEFT JOIN routes_info r ON t.route_id = r.route_id
        ORDER BY CAST(route_short_name AS INTEGER), route_short_name
    """)
    return jsonify([dict(ix) for ix in routes])

@app.route('/api/directions/<path:route_id>')
def get_directions(route_id):
    directions = query_db("""
        SELECT DISTINCT last_stop_name 
        FROM trips 
        WHERE route_id = ?
        ORDER BY last_stop_name
    """, (route_id,))
    return jsonify([row['last_stop_name'] for row in directions])

@app.route('/api/buses')
def get_filtered_buses():
    route_id = request.args.get('route_id')
    direction = request.args.get('direction')
    
    buses = query_db("""
        SELECT trip_id, vehicle_id, last_stop_name
        FROM trips
        WHERE route_id = ? AND last_stop_name = ?
        ORDER BY vehicle_id
    """, (route_id, direction))
    return jsonify([dict(ix) for ix in buses])

@app.route('/api/trip/<path:trip_id>')
def get_trip_details(trip_id):
    stops = query_db("""
        SELECT s.stop_sequence, 
               REPLACE(s.stop_id, 'stop_point:', '') as short_id,
               COALESCE(i.stop_name, 'Arrêt N° ' || REPLACE(s.stop_id, 'stop_point:', '')) as stop_name, 
               s.arrival_time, 
               s.delay 
        FROM stops s
        LEFT JOIN stops_info i ON s.stop_id = i.stop_id
        WHERE s.trip_id = ? AND s.arrival_time > 0
        ORDER BY s.stop_sequence
    """, (trip_id,))
    return jsonify([dict(ix) for ix in stops])

@app.route('/api/nearby_stops')
def get_nearby_stops():
    return jsonify({'status': 'disabled', 'reason': 'local_client_geolocation'}), 410

@app.route('/api/search_stops')
def search_stops():
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])

    clean_q = remove_accents(q)
    raw_stops = query_db("""
        SELECT stop_id, stop_name, stop_lat, stop_lon, parent_station, commune
        FROM stops_info
        WHERE NO_ACCENT(stop_name) LIKE ?
        ORDER BY
            CASE
                WHEN NO_ACCENT(stop_name) = ? THEN 0
                WHEN NO_ACCENT(stop_name) LIKE ? THEN 1
                ELSE 2
            END,
            stop_name
        LIMIT 300
    """, (f"%{clean_q}%", clean_q, f"{clean_q}%"))

    by_name = defaultdict(list)
    for s in raw_stops:
        name = (s['stop_name'] or '').strip()
        if not name:
            continue
        coords = _parse_stop_coords(s['stop_lat'], s['stop_lon'])
        commune = (s['commune'] or '').strip()
        by_name[name].append((s['stop_id'], (s['parent_station'] or '').strip(), coords, commune))

    result = []
    for stop_name, items in by_name.items():
        clusters = []
        for item in items:
            sid, parent, coords, _ = item
            placed = False
            for cl in clusters:
                same_parent = parent and any(parent == x[1] or parent == x[0] or sid == x[1] for x in cl)
                close_geo = (
                    coords is not None
                    and cl[0][2] is not None
                    and _haversine_km(cl[0][2][0], cl[0][2][1], coords[0], coords[1]) <= 0.5
                )
                if same_parent or close_geo:
                    cl.append(item)
                    placed = True
                    break
            if not placed:
                clusters.append([item])

        norm_name = remove_accents(stop_name)
        match_rank = 0 if norm_name == clean_q else (1 if norm_name.startswith(clean_q) else 2)

        for cl in clusters:
            canon_id = _pick_canonical_id([x[0] for x in cl])
            commune = next((x[3] for x in cl if x[3]), '')
            routes = get_routes_for_stop(canon_id)
            has_metro = 1 if any(r.get('route_type') == 1 for r in routes) else 0
            result.append({
                'stop_id': canon_id,
                'stop_name': stop_name,
                'commune': commune,
                'routes': routes,
                '_sort': (match_rank, -has_metro, -len(routes), norm_name),
            })

    result.sort(key=lambda x: x['_sort'])
    for r in result:
        r.pop('_sort', None)

    return jsonify(result[:SEARCH_LIMIT])

@app.route('/api/stop_routes/<path:stop_id>')
def get_stop_routes_endpoint(stop_id):
    return jsonify(get_routes_for_stop(stop_id))

def _get_stop_commune(group_ids):
    if not group_ids:
        return ""
    ph = ','.join(['?'] * len(group_ids))
    row = query_db(
        f"SELECT commune FROM stops_info WHERE stop_id IN ({ph}) AND commune IS NOT NULL AND TRIM(commune) != '' LIMIT 1",
        tuple(group_ids),
        one=True
    )
    return (row['commune'] or '').strip() if row else ""

@app.route('/api/stop_schedules/<path:stop_id>')
def get_stop_schedules(stop_id):
    min_time = int(time.time()) - 60
    all_stop_ids = _resolve_stop_group_ids(stop_id)
    commune = _get_stop_commune(all_stop_ids)
    if not all_stop_ids:
        resp = jsonify([])
        if commune:
            resp.headers['X-Stop-Commune'] = _url_quote(commune)
        return resp

    placeholders = ','.join(['?'] * len(all_stop_ids))
    query = f"""
        SELECT t.trip_id, s.stop_id,
               COALESCE(si.stop_code, '') as stop_code,
               COALESCE(si.platform_code, '') as platform_code,
               s.arrival_time, s.delay, t.last_stop_name,
               COALESCE(t.direction_id, '') as direction_id,
               COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) as route_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color
        FROM stops s
        JOIN trips t ON s.trip_id = t.trip_id
        LEFT JOIN routes_info r ON t.route_id = r.route_id
        LEFT JOIN stops_info si ON s.stop_id = si.stop_id
        WHERE s.stop_id IN ({placeholders})
          AND s.arrival_time >= ?
        ORDER BY s.arrival_time ASC
        LIMIT {SCHEDULES_LIMIT}
    """
    schedules = query_db(query, tuple(all_stop_ids) + (min_time,))

    seen = set()
    deduped = []
    for ix in schedules:
        row = dict(ix)
        key = (row.get('trip_id'), row.get('arrival_time'))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)

    distinct_quais = []
    seen_quais = set()
    for item in deduped:
        qid = (item.get('stop_id') or '').strip()
        if qid and qid not in seen_quais:
            seen_quais.add(qid)
            distinct_quais.append(qid)

    resp = jsonify(deduped)
    if commune:
        resp.headers['X-Stop-Commune'] = _url_quote(commune)
    if len(distinct_quais) == 2:
        resp.headers['X-Stop-Quais'] = _url_quote(json.dumps(distinct_quais))
    return resp

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=FLASK_DEBUG)


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    gotify_url = (os.environ.get("GOTIFY_URL") or "").strip().rstrip("/")
    gotify_token = (os.environ.get("GOTIFY_TOKEN") or "").strip()
    if not gotify_url or not gotify_token:
        return jsonify({"ok": False, "error": "Gotify non configuré"}), 503

    data = request.get_json(silent=True) or {}
    message_text = (data.get("message") or "").strip()
    contact_text = (data.get("contact") or "").strip()
    if not message_text:
        return jsonify({"ok": False, "error": "Message vide"}), 400

    title = "Tisséo Nano — Suggestion / Retour"
    body = message_text[:2000]
    if contact_text:
        body += f"\n\n--- Contact facultatif ---\n{contact_text[:300]}"

    try:
        req = urllib.request.Request(
            f"{gotify_url}/message?token={urllib.parse.quote(gotify_token)}",
            data=json.dumps({
                "title": title,
                "message": body,
                "priority": 4
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.getcode()
        return jsonify({"ok": 200 <= status < 300})
    except Exception:
        return jsonify({"ok": False, "error": "Échec de l'envoi Gotify"}), 502


GOTIFY_VALID = False

def check_gotify_config():
    global GOTIFY_VALID
    gotify_url = (os.environ.get("GOTIFY_URL") or "").strip().rstrip("/")
    gotify_token = (os.environ.get("GOTIFY_TOKEN") or "").strip()
    if not gotify_url or not gotify_token:
        GOTIFY_VALID = False
        print("ℹ Gotify non configuré : bouton masqué.", flush=True)
        return False
    try:
        req = urllib.request.Request(f"{gotify_url}/health", method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = 200 <= resp.getcode() < 300
    except Exception:
        ok = False
    GOTIFY_VALID = ok
    if ok:
        print("✔ Configuration Gotify validée au démarrage.", flush=True)
    else:
        print("⚠ Serveur Gotify inaccessible au démarrage : bouton désactivé.", flush=True)
    return GOTIFY_VALID

check_gotify_config()


MINIFIED_ASSET_CACHE = {}

def _minify_css_text(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    src = re.sub(r"\s+", " ", src)
    src = re.sub(r"\s*([{}:;,>+~])\s*", r"\1", src)
    return src.replace(";}", "}").strip()

def _minify_js_text(src: str) -> str:
    # Supprime les lignes de commentaire // hors URLs simples et compresse les espaces superflus
    lines = []
    for line in src.splitlines():
        s = line.strip()
        if not s or s.startswith("//"):
            continue
        lines.append(s)
    out = " ".join(lines)
    out = re.sub(r"\s*([=()+\-*/<>!&|?:;,{}])\s*", r"\1", out)
    return out.strip()

def _minify_html_text(src: str) -> str:
    src = re.sub(r"<!--[\s\S]*?-->", "", src)
    src = re.sub(r">\s+<", "><", src)
    return re.sub(r"\s{2,}", " ", src).strip()

def optimize_startup_assets():
    base_dir = pathlib.Path(__file__).resolve().parent
    # 1. Conversion images en WebP
    try:
        from PIL import Image
        for folder in (base_dir, base_dir / "templates", base_dir / "static"):
            if not folder.exists():
                continue
            for img_path in folder.rglob("*"):
                if img_path.suffix.lower() in {".png", ".jpg", ".jpeg"}:
                    webp_path = img_path.with_suffix(".webp")
                    try:
                        with Image.open(img_path) as im:
                            im.convert("RGBA").save(webp_path, "WEBP", quality=82, method=6)
                    except Exception:
                        pass
    except Exception:
        pass

    # 2. Minification JS / CSS / HTML en cache mémoire
    for folder in (base_dir, base_dir / "templates", base_dir / "static"):
        if not folder.exists():
            continue
        for f in folder.rglob("*"):
            if not f.is_file() or any(part in {".git", "__pycache__", "data"} for part in f.parts):
                continue
            ext = f.suffix.lower()
            if ext not in {".js", ".css", ".html"}:
                continue
            try:
                raw = f.read_text(encoding="utf-8")
                if ext == ".css":
                    MINIFIED_ASSET_CACHE[str(f)] = _minify_css_text(raw)
                elif ext == ".js":
                    MINIFIED_ASSET_CACHE[str(f)] = _minify_js_text(raw)
                elif ext == ".html":
                    MINIFIED_ASSET_CACHE[str(f)] = _minify_html_text(raw)
            except Exception:
                pass

optimize_startup_assets()


@app.route("/logo.webp")
def serve_logo_webp():
    base_dir = pathlib.Path(__file__).resolve().parent
    for cand in (base_dir / "logo.webp", base_dir / "templates" / "logo.webp", base_dir / "static" / "logo.webp"):
        if cand.exists():
            return send_file(str(cand), mimetype="image/webp")
    for cand in (base_dir / "logo.png", base_dir / "templates" / "logo.png", base_dir / "static" / "logo.png"):
        if cand.exists():
            return send_file(str(cand), mimetype="image/png")
    return ("Not found", 404)



@app.after_request
def _gzip_response(response):
    import gzip
    try:
        if response.direct_passthrough or response.status_code < 200 or response.status_code in (204, 304):
            return response
        if "Content-Encoding" in response.headers:
            return response
        accept_enc = request.headers.get("Accept-Encoding", "")
        if "gzip" not in accept_enc.lower():
            return response
        mime = (response.mimetype or "").lower()
        if not (mime.startswith("text/") or "json" in mime or "javascript" in mime or "xml" in mime):
            return response
        data = response.get_data()
        if not data or len(data) < 500:
            return response
        compressed = gzip.compress(data, compresslevel=6)
        if len(compressed) < len(data):
            response.set_data(compressed)
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Content-Length"] = str(len(compressed))
            vary = response.headers.get("Vary", "")
            if "accept-encoding" not in vary.lower():
                response.headers["Vary"] = (vary + ", Accept-Encoding").lstrip(", ")
    except Exception:
        pass
    return response
