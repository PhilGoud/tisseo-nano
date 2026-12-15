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
from flask import Flask, jsonify, render_template, request, send_from_directory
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

numeric_log_level = getattr(logging, LOG_LEVEL, logging.INFO)
logging.basicConfig(level=numeric_log_level, format='%(asctime)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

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
                wheelchair_boarding TEXT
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
    rows = cur.execute("SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops_info WHERE stop_name IS NOT NULL AND TRIM(stop_name)!=''").fetchall()
    by_key = {}
    for sid, sname, lat_r, lon_r in rows:
        k = _stop_merge_key(sname)
        if not k:
            continue
        try:
            lat = float(lat_r) if lat_r not in (None, '') else None
            lon = float(lon_r) if lon_r not in (None, '') else None
        except (ValueError, TypeError):
            lat = lon = None
        by_key.setdefault(k, []).append((sid, sname.strip(), lat, lon))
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
                if anc[2] is not None and anc[3] is not None and item[2] is not None and item[3] is not None:
                    d = _haversine_km(anc[2], anc[3], item[2], item[3])
                    if d <= max_distance_km:
                        cl.append((item, round(d, 4)))
                        placed = True
                        break
                else:
                    cl.append((item, None))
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
                    cur.execute('INSERT OR REPLACE INTO stop_merges (raw_stop_id, canonical_stop_id, canonical_stop_name, distance_km, merged_at) VALUES (?, ?, ?, ?, ?)', (m[0], canon_id, canon_name, dist_km, now_ts))
                    merged_cnt += 1

    init_stops = []
    full_stops = []
    for sid, sname, lat_r, lon_r in rows:
        try:
            lat = float(lat_r) if lat_r not in (None, "") else None
            lon = float(lon_r) if lon_r not in (None, "") else None
        except (ValueError, TypeError):
            lat = lon = None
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
                    cur.execute("INSERT OR REPLACE INTO stop_merges (raw_stop_id,canonical_stop_id,canonical_stop_name,distance_km,merged_at) VALUES (?,?,?,?,?)", (isid, csid, cname, round(d, 4), now_ts))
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

def load_static_data():
    with sqlite3.connect(DB_FILE) as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM stops_info")
        if cur.fetchone()[0] == 0 and os.path.exists(STOPS_FILE):
            logger.info("▶ Ingestion des stops depuis stops.txt...")
            try:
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
                        row.get('wheelchair_boarding', '')
                    ) for row in reader]
                    cur.executemany("""
                        INSERT OR REPLACE INTO stops_info 
                        (stop_id, stop_code, stop_name, stop_lat, stop_lon, location_type, parent_station, platform_code, wheelchair_boarding)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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

def populate_rt_db(data):
    with sqlite3.connect(DB_FILE) as conn:
        c = conn.cursor()
        c.executescript('DELETE FROM alerts; DELETE FROM trips; DELETE FROM stops;')
        
        for entity in data.get('entity', []):
            if 'alert' in entity:
                alert = entity['alert']
                route_id = alert.get('informed_entity', [{}])[0].get('route_id', 'Global')
                header = alert.get('header_text', {}).get('translation', [{}])[0].get('text', 'Info')
                desc = alert.get('description_text', {}).get('translation', [{}])[0].get('text', '')
                c.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?, ?, ?)", (entity['id'], route_id, header, desc, alert.get('severity_level', 0)))
            
            elif 'trip_update' in entity:
                tu = entity['trip_update']
                trip_info = tu.get('trip', {})
                trip_id = trip_info.get('trip_id')
                if trip_id:
                    route_id = trip_info.get('route_id', 'Inconnue')
                    vehicle_id = tu.get('vehicle', {}).get('id', 'Inconnu')
                    rt_dir = trip_info.get('direction_id')
                    direction_id = str(rt_dir).strip() if rt_dir is not None and str(rt_dir).strip() != '' else ''
                    if not direction_id:
                        res_dir = c.execute("SELECT direction_id FROM trip_directions WHERE trip_id = ?", (trip_id,)).fetchone()
                        if res_dir and res_dir[0] is not None:
                            direction_id = str(res_dir[0]).strip()
                    
                    stop_updates = tu.get('stop_time_update', [])
                    last_stop_id = str(stop_updates[-1].get('stop_id', '')) if stop_updates else ''
                    
                    last_stop_name = "Terminus inconnu"
                    if last_stop_id:
                        res = c.execute("SELECT stop_name FROM stops_info WHERE stop_id = ?", (last_stop_id,)).fetchone()
                        if res and res[0]:
                            last_stop_name = res[0]

                    c.execute(
                        "INSERT OR REPLACE INTO trips (trip_id, route_id, vehicle_id, last_stop_name, direction_id) VALUES (?, ?, ?, ?, ?)",
                        (trip_id, route_id, vehicle_id, last_stop_name, direction_id)
                    )
                    
                    for stop in stop_updates:
                        stop_id = str(stop.get('stop_id', ''))
                        arr_time = stop.get('arrival', {}).get('time', 0)
                        delay = stop.get('arrival', {}).get('delay', 0)
                        c.execute("INSERT INTO stops VALUES (?, ?, ?, ?, ?)", (trip_id, stop.get('stop_sequence', 0), stop_id, arr_time, delay))
        conn.commit()

def check_and_update_data():
    with _rt_update_lock:
        init_db()
        load_static_data()
        
        current_time = time.time()
        if os.path.exists(CACHE_FILE) and (current_time - os.path.getmtime(CACHE_FILE) < CACHE_DURATION):
            return
                
        logger.info("▶ Récupération temps réel en cours...")
        try:
            resp = requests.get(GTFS_RT_URL, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            with open(CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump(data, f)
        except Exception as e:
            logger.error(f"Erreur de téléchargement : {e}")
            return

        try:
            populate_rt_db(data)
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

def _resolve_stop_group_ids(stop_id):
    full_stop_id = f"stop_point:{stop_id}" if not stop_id.startswith('stop_point:') else stop_id
    area_stop_id = f"stop_area:{stop_id}" if not stop_id.startswith('stop_area:') else stop_id

    stop_info = query_db("""
        SELECT stop_id, stop_name, location_type, parent_station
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

        matched_stops = query_db("""
            SELECT stop_id FROM stops_info
            WHERE stop_id = ?
               OR (? != '' AND parent_station = ?)
               OR (? != '' AND LOWER(TRIM(stop_name)) = LOWER(?))
               OR (? != '' AND parent_station IN (
                   SELECT stop_id FROM stops_info WHERE LOWER(TRIM(stop_name)) = LOWER(?)
               ))
        """, (
            target_id,
            group_parent, group_parent,
            stop_name, stop_name,
            stop_name, stop_name,
        ))
        candidate_ids = [r['stop_id'] for r in matched_stops if r['stop_id']]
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

# --- ROUTES HTML ---

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/display/<path:stop_id>')
def display_stop(stop_id):
    full_stop_id = f"stop_point:{stop_id}" if not stop_id.startswith('stop_point:') else stop_id
    stop_info = query_db("SELECT stop_name FROM stops_info WHERE stop_id = ? OR REPLACE(stop_id, 'stop_point:', '') = ?", 
                         (full_stop_id, stop_id), one=True)
    stop_name = stop_info['stop_name'] if stop_info else f"Arrêt {stop_id}"
    clean_id = stop_id.replace('stop_point:', '')
    return render_template('display.html', stop_id=clean_id, stop_name=stop_name)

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
    lat_str = request.args.get('lat')
    lon_str = request.args.get('lon')
    
    if not lat_str or not lon_str:
        return jsonify([])
        
    try:
        user_lat = float(lat_str)
        user_lon = float(lon_str)
    except ValueError:
        return jsonify([])

    stops = query_db("SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops_info WHERE stop_lat IS NOT NULL AND stop_lat != ''")
    
    distances = []
    for s in stops:
        try:
            s_lat = float(s['stop_lat'])
            s_lon = float(s['stop_lon'])
            dist = _haversine_km(user_lat, user_lon, s_lat, s_lon)
            distances.append({
                'stop_id': s['stop_id'].replace('stop_point:', ''),
                'stop_name': s['stop_name'],
                'distance': round(dist, 2)
            })
        except (ValueError, TypeError):
            continue
            
    closest_stops = {}
    for d in distances:
        name = d['stop_name']
        if name not in closest_stops or d['distance'] < closest_stops[name]['distance']:
            closest_stops[name] = d
            
    sorted_stops = sorted(closest_stops.values(), key=lambda x: x['distance'])[:NEARBY_STOPS_LIMIT]
    for item in sorted_stops:
        item['routes'] = get_routes_for_stop(item['stop_id'])
    return jsonify(sorted_stops)

@app.route('/api/search_stops')
def search_stops():
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])
    
    clean_q = remove_accents(q)
    pool_limit = SEARCH_LIMIT * 3
    stops = query_db(f"""
        SELECT REPLACE(MIN(stop_id), 'stop_point:', '') as stop_id, stop_name 
        FROM stops_info 
        WHERE NO_ACCENT(stop_name) LIKE ? 
        GROUP BY stop_name
        ORDER BY
            CASE
                WHEN NO_ACCENT(stop_name) = ? THEN 0
                WHEN NO_ACCENT(stop_name) LIKE ? THEN 1
                ELSE 2
            END,
            stop_name
        LIMIT {pool_limit}
    """, (f"%{clean_q}%", clean_q, f"{clean_q}%"))

    result = []
    for ix in stops:
        row = dict(ix)
        routes = get_routes_for_stop(row['stop_id'])
        row['routes'] = routes
        norm_name = remove_accents(row['stop_name'])
        match_rank = 0 if norm_name == clean_q else (1 if norm_name.startswith(clean_q) else 2)
        has_metro = 1 if any(r.get('route_type') == 1 for r in routes) else 0
        row['_sort'] = (match_rank, -has_metro, -len(routes), norm_name)
        result.append(row)

    result.sort(key=lambda x: x['_sort'])
    for r in result:
        r.pop('_sort', None)

    return jsonify(result[:SEARCH_LIMIT])

@app.route('/api/stop_routes/<path:stop_id>')
def get_stop_routes_endpoint(stop_id):
    return jsonify(get_routes_for_stop(stop_id))

@app.route('/api/stop_schedules/<path:stop_id>')
def get_stop_schedules(stop_id):
    min_time = int(time.time()) - 60
    all_stop_ids = _resolve_stop_group_ids(stop_id)
    if not all_stop_ids:
        return jsonify([])

    placeholders = ','.join(['?'] * len(all_stop_ids))
    query = f"""
        SELECT t.trip_id, s.arrival_time, s.delay, t.last_stop_name,
               COALESCE(t.direction_id, '') as direction_id,
               COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) as route_name,
               COALESCE(r.route_color, 'e36c0a') as route_color,
               COALESCE(r.route_text_color, 'ffffff') as route_text_color
        FROM stops s
        JOIN trips t ON s.trip_id = t.trip_id
        LEFT JOIN routes_info r ON t.route_id = r.route_id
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

    return jsonify(deduped)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=FLASK_DEBUG)
