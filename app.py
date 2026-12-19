import csv
import fcntl
import json
import logging
import math
import os
import pathlib
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from urllib.parse import quote as _url_quote

import requests
from flask import Flask, jsonify, render_template, request, send_file, send_from_directory

def remove_accents(input_str):
    if not input_str:
        return ""
    nfkd_form = unicodedata.normalize('NFKD', input_str)
    s = "".join([c for c in nfkd_form if not unicodedata.combining(c)]).lower()
    s = re.sub(r"[-–—]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()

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
DB_FILE = os.path.join(TMP_DIR, "tousteo.db")
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))

if USE_POSTGRES:
    import psycopg2
    from psycopg2.extras import RealDictCursor, execute_batch
    from psycopg2.pool import ThreadedConnectionPool

_PG_POOL = None
_PG_POOL_PID = None
_PG_POOL_LOCK = threading.Lock()

def _get_pg_pool(timeout=10.0):
    global _PG_POOL, _PG_POOL_PID
    pid = os.getpid()
    if _PG_POOL is not None and _PG_POOL_PID == pid:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None and _PG_POOL_PID == pid:
            return _PG_POOL
        _PG_POOL = ThreadedConnectionPool(
            minconn=1,
            maxconn=int(os.environ.get("PG_POOL_MAX", 12)),
            dsn=DATABASE_URL,
            connect_timeout=max(5, int(timeout)),
        )
        _PG_POOL_PID = pid
        return _PG_POOL

class _DBCursor:
    def __init__(self, cur):
        self._cur = cur
    def execute(self, sql, args=()):
        if USE_POSTGRES:
            # Échapper les % littéraux avant de remplacer ? par %s pour psycopg2
            sql_pg = sql.replace("%", "%%").replace("?", "%s")
            sql_pg = sql_pg.replace("INSERT OR REPLACE INTO ", "INSERT INTO ")
            sql_pg = sql_pg.replace("INSERT OR IGNORE INTO ", "INSERT INTO ")
            sql_pg = sql_pg.replace("GLOB ", "ILIKE ")
            self._cur.execute(sql_pg, args)
        else:
            self._cur.execute(sql, args)
        return self
    def executemany(self, sql, seq_of_params):
        rows = list(seq_of_params)
        if not rows:
            return self
        if USE_POSTGRES:
            sql_pg = sql.replace("?", "%s")
            sql_pg = sql_pg.replace("INSERT OR REPLACE INTO ", "INSERT INTO ")
            sql_pg = sql_pg.replace("INSERT OR IGNORE INTO ", "INSERT INTO ")
            execute_batch(self._cur, sql_pg, rows, page_size=2000)
        else:
            self._cur.executemany(sql, rows)
        return self
    def fetchone(self):
        return self._cur.fetchone()
    def fetchall(self):
        return self._cur.fetchall()
    def __iter__(self):
        return iter(self._cur)

class _DBConn:
    def __init__(self, raw_conn, pool=None):
        self._conn = raw_conn
        self._pool = pool
        self._released = False
    def cursor(self):
        if USE_POSTGRES:
            return _DBCursor(self._conn.cursor(cursor_factory=RealDictCursor))
        self._conn.row_factory = sqlite3.Row
        return _DBCursor(self._conn.cursor())
    def execute(self, sql, args=()):
        return self.cursor().execute(sql, args)
    def commit(self):
        self._conn.commit()
    def rollback(self):
        self._conn.rollback()
    def close(self):
        if self._released:
            return
        self._released = True
        if self._pool is not None:
            try:
                is_closed = bool(getattr(self._conn, "closed", 0))
                if not is_closed:
                    try:
                        self._conn.rollback()
                    except Exception:
                        is_closed = True
                self._pool.putconn(self._conn, close=is_closed)
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
        else:
            self._conn.close()
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type:
                self._conn.rollback()
            else:
                self._conn.commit()
        finally:
            self.close()
        return False


def _row_first(row, default=0):
    if row is None:
        return default
    if isinstance(row, dict):
        return next(iter(row.values()), default)
    try:
        return row[0]
    except Exception:
        return default

def _open_db_conn(timeout=10.0):
    if USE_POSTGRES:
        pool = _get_pg_pool(timeout=timeout)
        conn = pool.getconn()
        conn.autocommit = False
        return _DBConn(conn, pool=pool)
    conn = sqlite3.connect(DB_FILE, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return _DBConn(conn)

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
    ddl_statements = [
        """CREATE TABLE IF NOT EXISTS alerts (
            id TEXT PRIMARY KEY, route_id TEXT, header TEXT, description TEXT, severity INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS trips (
            trip_id TEXT PRIMARY KEY, route_id TEXT, vehicle_id TEXT, last_stop_name TEXT, direction_id TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS stops (
            trip_id TEXT, stop_sequence INTEGER, stop_id TEXT, arrival_time BIGINT, delay INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS stops_info (
            stop_id TEXT PRIMARY KEY,
            stop_code TEXT,
            stop_name TEXT,
            stop_lat DOUBLE PRECISION,
            stop_lon DOUBLE PRECISION,
            location_type TEXT,
            parent_station TEXT,
            platform_code TEXT,
            wheelchair_boarding TEXT,
            commune TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS routes_info (
            route_id TEXT PRIMARY KEY,
            agency_id TEXT,
            route_short_name TEXT,
            route_long_name TEXT,
            route_color TEXT,
            route_text_color TEXT,
            route_type INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS stop_routes (
            stop_id TEXT NOT NULL,
            route_id TEXT NOT NULL,
            PRIMARY KEY (stop_id, route_id)
        )""",
        """CREATE TABLE IF NOT EXISTS trip_directions (
            trip_id TEXT PRIMARY KEY,
            direction_id TEXT,
            trip_headsign TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS stop_route_directions (
            stop_id TEXT NOT NULL,
            route_id TEXT NOT NULL,
            dir_key TEXT NOT NULL,
            headsign TEXT NOT NULL,
            trip_count INTEGER DEFAULT 0,
            PRIMARY KEY (stop_id, route_id, dir_key)
        )""",
        """CREATE TABLE IF NOT EXISTS gtfs_trips (
            trip_id TEXT PRIMARY KEY,
            route_id TEXT NOT NULL,
            direction_id TEXT,
            trip_headsign TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS gtfs_stop_times (
            trip_id TEXT NOT NULL,
            stop_sequence INTEGER NOT NULL,
            stop_id TEXT NOT NULL,
            arrival_sec INTEGER,
            departure_sec INTEGER,
            arrival_raw TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS gtfs_ingest_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS metro_schedule (
            day_key TEXT NOT NULL,
            trip_id TEXT NOT NULL,
            stop_sequence INTEGER NOT NULL,
            stop_id TEXT NOT NULL,
            stop_name TEXT,
            arrival_time BIGINT NOT NULL,
            route_id TEXT,
            last_stop_name TEXT,
            direction_id TEXT,
            route_name TEXT,
            route_color TEXT,
            route_text_color TEXT,
            PRIMARY KEY (day_key, trip_id, stop_sequence, stop_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_stops_arrival_time ON stops(arrival_time)",
        "CREATE INDEX IF NOT EXISTS idx_stops_trip_seq ON stops(trip_id, stop_sequence)",
        "CREATE INDEX IF NOT EXISTS idx_stops_stop_id ON stops(stop_id)",
        "CREATE INDEX IF NOT EXISTS idx_trips_route_id ON trips(route_id)",
        "CREATE INDEX IF NOT EXISTS idx_gtfs_trips_route ON gtfs_trips(route_id)",
        "CREATE INDEX IF NOT EXISTS idx_gtfs_st_trip ON gtfs_stop_times(trip_id)",
        "CREATE INDEX IF NOT EXISTS idx_gtfs_st_stop ON gtfs_stop_times(stop_id)",
        "CREATE INDEX IF NOT EXISTS idx_metro_schedule_arr ON metro_schedule(arrival_time)",
        """CREATE TABLE IF NOT EXISTS ban_streets_31 (
            id SERIAL PRIMARY KEY,
            street_name TEXT NOT NULL,
            postcode TEXT,
            commune TEXT,
            lat DOUBLE PRECISION NOT NULL,
            lon DOUBLE PRECISION NOT NULL,
            points_count INTEGER DEFAULT 1
        )""" if USE_POSTGRES else """CREATE TABLE IF NOT EXISTS ban_streets_31 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            street_name TEXT NOT NULL,
            postcode TEXT,
            commune TEXT,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            points_count INTEGER DEFAULT 1
        )""",
        "CREATE INDEX IF NOT EXISTS idx_ban_streets_31_name ON ban_streets_31(street_name)",
        "CREATE INDEX IF NOT EXISTS idx_ban_streets_31_commune ON ban_streets_31(commune)",
    ]
    with _open_db_conn(timeout=15.0) as conn:
        c = conn.cursor()
        for stmt in ddl_statements:
            try:
                c.execute(stmt)
            except Exception as ddl_err:
                err_txt = str(ddl_err)
                if "pg_type_typname_nsp_index" not in err_txt and "already exists" not in err_txt:
                    logger.warning(f"[init_db] DDL ignoré ({stmt[:40]}...): {ddl_err}")
                if USE_POSTGRES:
                    conn.rollback()
                    c = conn.cursor()
        if not USE_POSTGRES:
            try:
                c.execute("PRAGMA journal_mode=WAL;")
                c.execute("PRAGMA synchronous=NORMAL;")
                c.execute("PRAGMA temp_store=MEMORY;")
                c.execute("PRAGMA busy_timeout=5000;")
            except Exception:
                pass
        try:
            if USE_POSTGRES:
                has_col = c.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='trips' AND column_name='direction_id'"
                ).fetchone()
                if not has_col:
                    c.execute("ALTER TABLE trips ADD COLUMN direction_id TEXT")
            else:
                c.execute("ALTER TABLE trips ADD COLUMN direction_id TEXT")
        except Exception as alt_err:
            logger.warning(f"[init_db] ALTER TABLE trips ignoré: {alt_err}")
            if USE_POSTGRES:
                conn.rollback()
                c = conn.cursor()
        conn.commit()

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


def _hms_to_sec_of_day(hms_str):
    s = (hms_str or "").strip()
    parts = s.split(":")
    if len(parts) != 3:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1])
        sec = int(float(parts[2]))
        if h < 0 or m < 0 or m >= 60 or sec < 0 or sec >= 60:
            return None
        return h * 3600 + m * 60 + sec
    except ValueError:
        return None

def sync_gtfs_files_to_db(conn):
    if not (os.path.exists(TRIPS_FILE) and os.path.exists(STOP_TIMES_FILE)):
        return
    try:
        sig = f"{os.path.getmtime(TRIPS_FILE)}:{os.path.getsize(TRIPS_FILE)}|{os.path.getmtime(STOP_TIMES_FILE)}:{os.path.getsize(STOP_TIMES_FILE)}"
    except OSError:
        sig = "unknown"

    cur = conn.cursor()
    row_meta = cur.execute("SELECT value FROM gtfs_ingest_meta WHERE key = ?", ("gtfs_trips_stop_times",)).fetchone()
    prev_sig = (row_meta["value"] if isinstance(row_meta, dict) else row_meta[0]) if row_meta else None
    cnt_trips = cur.execute("SELECT COUNT(*) AS cnt FROM gtfs_trips").fetchone()
    n_trips = (cnt_trips["cnt"] if isinstance(cnt_trips, dict) else cnt_trips[0]) if cnt_trips else 0
    cnt_st = cur.execute("SELECT COUNT(*) AS cnt FROM gtfs_stop_times").fetchone()
    n_st = (cnt_st["cnt"] if isinstance(cnt_st, dict) else cnt_st[0]) if cnt_st else 0

    if prev_sig == sig and n_trips > 0 and n_st > 0:
        return

    logger.info("[gtfs/db] Chargement trips.txt et stop_times.txt en base...")
    t0 = time.perf_counter()
    trips_rows = []
    with open(TRIPS_FILE, mode="r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            tid = (row.get("trip_id") or "").strip()
            rid = (row.get("route_id") or "").strip()
            if tid and rid:
                trips_rows.append((
                    tid,
                    rid,
                    (row.get("direction_id") or "").strip(),
                    (row.get("trip_headsign") or "").strip(),
                ))

    st_rows = []
    with open(STOP_TIMES_FILE, mode="r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            tid = (row.get("trip_id") or "").strip()
            sid = (row.get("stop_id") or "").strip()
            if not (tid and sid):
                continue
            try:
                seq = int(row.get("stop_sequence") or 0)
            except ValueError:
                seq = 0
            arr_raw = (row.get("arrival_time") or "").strip()
            dep_raw = (row.get("departure_time") or "").strip()
            arr_sec = _hms_to_sec_of_day(arr_raw or dep_raw)
            dep_sec = _hms_to_sec_of_day(dep_raw or arr_raw)
            st_rows.append((tid, seq, sid, arr_sec, dep_sec, arr_raw or dep_raw))

    cur.execute("DELETE FROM gtfs_stop_times")
    cur.execute("DELETE FROM gtfs_trips")
    cur.executemany(
        "INSERT INTO gtfs_trips (trip_id, route_id, direction_id, trip_headsign) VALUES (?, ?, ?, ?)",
        trips_rows,
    )
    cur.executemany(
        "INSERT INTO gtfs_stop_times (trip_id, stop_sequence, stop_id, arrival_sec, departure_sec, arrival_raw) VALUES (?, ?, ?, ?, ?, ?)",
        st_rows,
    )
    if USE_POSTGRES:
        cur.execute(
            "INSERT INTO gtfs_ingest_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            ("gtfs_trips_stop_times", sig),
        )
    else:
        cur.execute(
            "INSERT OR REPLACE INTO gtfs_ingest_meta (key, value) VALUES (?, ?)",
            ("gtfs_trips_stop_times", sig),
        )
    conn.commit()
    logger.info(f"[gtfs/db] {len(trips_rows)} trips et {len(st_rows)} stop_times en base en {(time.perf_counter()-t0)*1000:.0f} ms")

def load_stop_routes(conn):
    sync_gtfs_files_to_db(conn)

    cur = conn.cursor()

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
        for row in cur.execute("SELECT trip_id, route_id, direction_id, trip_headsign FROM gtfs_trips").fetchall():
            r_d = dict(row) if not isinstance(row, dict) else row
            tid = (r_d.get('trip_id') or '').strip()
            rid = (r_d.get('route_id') or '').strip()
            did = (r_d.get('direction_id') or '').strip()
            hs = _clean_headsign(r_d.get('trip_headsign') or '', route_short_names.get(rid, ''))
            if tid and rid:
                trip_meta[tid] = (rid, did, hs)

        stop_to_routes = defaultdict(set)
        raw_dir_counts = defaultdict(Counter)
        trip_last_stop = {}

        for row in cur.execute("SELECT trip_id, stop_id, stop_sequence FROM gtfs_stop_times").fetchall():
            r_d = dict(row) if not isinstance(row, dict) else row
            tid = (r_d.get('trip_id') or '').strip()
            sid = (r_d.get('stop_id') or '').strip()
            meta = trip_meta.get(tid)
            if not (sid and meta):
                continue
            rid, did, hs = meta
            stop_to_routes[sid].add(rid)
            seq = int(r_d.get('stop_sequence') or 0)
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
            "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='stop_merges'" if USE_POSTGRES else "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_merges'"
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

STREETS_31_FILE = os.path.join(DATA_DIR, "streets_31.csv")
_STREETS_CACHE = {}
_STREETS_CACHE_TTL_SEC = 60.0
_STREETS_SYNC_LOCK = threading.Lock()
_STREETS_SYNCED_SIG = None
BAN_FILTER_VERSION = "tousteo_commune_tbl_v4"

TOUSTEO_FALLBACK_BBOX = (43.35, 43.84, 1.12, 1.68)


def _norm_commune_key(name):
    s = remove_accents(name or "")
    s = re.sub(r"['’`]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_COMMUNE_STOPS_MEM = {"loaded_at": 0.0, "communes": set(), "counts": {}}


def _ensure_commune_stops_table(conn):
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS commune_stops (
            commune_key TEXT PRIMARY KEY,
            commune_label TEXT NOT NULL,
            stops_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_commune_stops_cnt ON commune_stops(stops_count)")
    conn.commit()


def rebuild_commune_stops(conn=None):
    counts_by_key = {}
    label_by_key = {}

    def _collect(c_obj):
        rows = c_obj.execute(
            """SELECT commune,
                      SUM(CASE WHEN COALESCE(location_type, '') != '1' THEN 1 ELSE 0 END) AS phys_cnt,
                      COUNT(*) AS total_cnt
               FROM stops_info
               WHERE commune IS NOT NULL AND TRIM(commune) != ''
               GROUP BY commune"""
        ).fetchall()
        for r in rows or []:
            d = dict(r) if not isinstance(r, dict) else r
            raw_c = _clean_spaces(d.get("commune") or "")
            ck = _norm_commune_key(raw_c)
            if not ck:
                continue
            cnt = int(d.get("phys_cnt") or 0) or int(d.get("total_cnt") or 0)
            if cnt > 0:
                counts_by_key[ck] = counts_by_key.get(ck, 0) + cnt
                if ck not in label_by_key:
                    label_by_key[ck] = raw_c

    try:
        if conn is not None:
            _collect(conn.cursor())
        else:
            with _open_db_conn(timeout=10.0) as tmp_c:
                _collect(tmp_c.cursor())
    except Exception:
        pass

    if not counts_by_key and os.path.exists(STOPS_FILE):
        try:
            resolve_commune = _build_commune_resolver()
            with open(STOPS_FILE, mode="r", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    if str(row.get("location_type") or "").strip() == "1":
                        continue
                    raw_c = _clean_spaces(resolve_commune(row.get("stop_lat", ""), row.get("stop_lon", "")))
                    ck = _norm_commune_key(raw_c)
                    if ck:
                        counts_by_key[ck] = counts_by_key.get(ck, 0) + 1
                        if ck not in label_by_key:
                            label_by_key[ck] = raw_c
        except Exception:
            pass

    rows_to_save = [
        (ck, label_by_key.get(ck, ck), int(cnt))
        for ck, cnt in sorted(counts_by_key.items(), key=lambda x: (-x[1], x[0]))
    ]

    def _write(c_obj):
        _ensure_commune_stops_table(c_obj._conn if hasattr(c_obj, "_conn") else conn)
        cur = c_obj.cursor()
        cur.execute("DELETE FROM commune_stops")
        if rows_to_save:
            cur.executemany(
                "INSERT INTO commune_stops (commune_key, commune_label, stops_count) VALUES (?, ?, ?)",
                rows_to_save,
            )
        c_obj.commit()

    try:
        if conn is not None:
            _write(conn)
        else:
            with _open_db_conn(timeout=15.0) as w_conn:
                _write(w_conn)
    except Exception as e:
        logger.warning(f"[communes/db] Mise à jour commune_stops ignorée: {e}")

    _COMMUNE_STOPS_MEM["loaded_at"] = time.monotonic()
    _COMMUNE_STOPS_MEM["communes"] = set(counts_by_key.keys())
    _COMMUNE_STOPS_MEM["counts"] = counts_by_key
    return counts_by_key


def _get_tousteo_served_scope(conn=None):
    now_m = time.monotonic()
    if _COMMUNE_STOPS_MEM["counts"] and (now_m - _COMMUNE_STOPS_MEM["loaded_at"]) < 600.0:
        return _COMMUNE_STOPS_MEM

    counts = {}
    try:
        rows = query_db("SELECT commune_key, stops_count FROM commune_stops")
        for r in rows or []:
            d = dict(r) if not isinstance(r, dict) else r
            ck = (d.get("commune_key") or "").strip()
            if ck:
                counts[ck] = int(d.get("stops_count") or 0)
    except Exception:
        counts = {}

    if not counts:
        counts = rebuild_commune_stops(conn=conn)
    else:
        _COMMUNE_STOPS_MEM["loaded_at"] = now_m
        _COMMUNE_STOPS_MEM["communes"] = set(counts.keys())
        _COMMUNE_STOPS_MEM["counts"] = counts

    return _COMMUNE_STOPS_MEM


def _commune_stops_count(commune_name):
    ck = _norm_commune_key(commune_name)
    if not ck:
        return 0
    scope = _get_tousteo_served_scope()
    return int(scope["counts"].get(ck, 0))


def _ensure_streets_table(conn):
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS ban_streets_31 (
            id SERIAL PRIMARY KEY,
            street_name TEXT NOT NULL,
            postcode TEXT,
            commune TEXT,
            lat DOUBLE PRECISION NOT NULL,
            lon DOUBLE PRECISION NOT NULL,
            points_count INTEGER DEFAULT 1,
            city_stops_count INTEGER DEFAULT 0
        )
    """ if USE_POSTGRES else """
        CREATE TABLE IF NOT EXISTS ban_streets_31 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            street_name TEXT NOT NULL,
            postcode TEXT,
            commune TEXT,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            points_count INTEGER DEFAULT 1,
            city_stops_count INTEGER DEFAULT 0
        )
    """)
    try:
        if USE_POSTGRES:
            has_cs = c.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='ban_streets_31' AND column_name='city_stops_count'"
            ).fetchone()
            if not has_cs:
                c.execute("ALTER TABLE ban_streets_31 ADD COLUMN city_stops_count INTEGER DEFAULT 0")
        else:
            cols = [r["name"] for r in c.execute("PRAGMA table_info(ban_streets_31)").fetchall()]
            if "city_stops_count" not in cols:
                c.execute("ALTER TABLE ban_streets_31 ADD COLUMN city_stops_count INTEGER DEFAULT 0")
    except Exception:
        if USE_POSTGRES:
            conn.rollback()
            c = conn.cursor()
    c.execute("CREATE INDEX IF NOT EXISTS idx_ban_streets_31_name ON ban_streets_31(street_name)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ban_streets_31_commune ON ban_streets_31(commune)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ban_streets_31_cstops ON ban_streets_31(city_stops_count)")
    conn.commit()


_STREETS_MEM_INDEX = {"rows": None, "sig": None}
_STREETS_MEM_LOCK = threading.Lock()
_STOPS_MEM_INDEX = {"stops": None, "routes_by_sid": None}
_STOPS_MEM_LOCK = threading.Lock()


def _invalidate_streets_mem_index():
    # Garde l'index courant lisible pendant la reconstruction ; force le rafraîchissement au prochain build/warmup
    with _STREETS_MEM_LOCK:
        _STREETS_MEM_INDEX["sig"] = None


def _invalidate_stops_mem_index():
    # Garde l'index courant lisible pendant la reconstruction ; ne met pas None tant qu'un nouvel index n'est pas prêt
    with _STOPS_MEM_LOCK:
        _STOPS_MEM_INDEX["dirty"] = True


def _get_streets_mem_rows():
    sig = _STREETS_SYNCED_SIG
    with _STREETS_MEM_LOCK:
        if _STREETS_MEM_INDEX["rows"] is not None and _STREETS_MEM_INDEX["sig"] == sig:
            return _STREETS_MEM_INDEX["rows"]

    rows = query_db("""
        SELECT street_name, postcode, commune, lat, lon, points_count,
               COALESCE(city_stops_count, 0) AS city_stops_count
        FROM ban_streets_31
        WHERE street_name IS NOT NULL AND TRIM(street_name) != ''
        ORDER BY
            COALESCE(city_stops_count, 0) DESC,
            COALESCE(points_count, 1) DESC,
            street_name ASC
    """) or []

    scope = _get_tousteo_served_scope()
    counts_map = scope["counts"]
    built = []
    for r in rows:
        d = dict(r)
        sname = (d.get("street_name") or "").strip()
        if not sname:
            continue
        commune = (d.get("commune") or "").strip()
        pts = int(d.get("points_count") or 1)
        c_stops = int(d.get("city_stops_count") or counts_map.get(_norm_commune_key(commune), 0))
        hay = f"{remove_accents(sname).lower()} {remove_accents(commune).lower()}".strip()
        built.append((hay, {
            "kind": "street",
            "street_name": sname,
            "label": sname,
            "postcode": (d.get("postcode") or "").strip(),
            "commune": commune,
            "lat": d.get("lat"),
            "lon": d.get("lon"),
            "points_count": pts,
            "_city_stops": c_stops,
        }))

    with _STREETS_MEM_LOCK:
        _STREETS_MEM_INDEX["rows"] = built
        _STREETS_MEM_INDEX["sig"] = _STREETS_SYNCED_SIG
    return built


def _get_stops_mem_index():
    with _STOPS_MEM_LOCK:
        if (
            _STOPS_MEM_INDEX["stops"] is not None
            and _STOPS_MEM_INDEX["routes_by_sid"] is not None
            and not _STOPS_MEM_INDEX.get("dirty")
        ):
            return _STOPS_MEM_INDEX["stops"], _STOPS_MEM_INDEX["routes_by_sid"]

    rows = query_db("""
        SELECT stop_id, stop_name, stop_lat, stop_lon, commune, location_type
        FROM stops_info
        WHERE stop_name IS NOT NULL AND TRIM(stop_name) != ''
        ORDER BY
            CASE WHEN stop_id LIKE 'stop_area:%' THEN 0 ELSE 1 END,
            stop_name ASC
    """) or []

    r_rows = query_db("""
        SELECT DISTINCT sr.stop_id,
               r.route_short_name,
               COALESCE(r.route_color, 'e36c0a') AS route_color,
               COALESCE(r.route_text_color, 'ffffff') AS route_text_color
        FROM stop_routes sr
        JOIN routes_info r ON sr.route_id = r.route_id
        WHERE r.route_short_name IS NOT NULL AND TRIM(r.route_short_name) != ''
        ORDER BY r.route_short_name ASC
    """) or []

    routes_by_sid = defaultdict(list)
    for rr in r_rows:
        rd = dict(rr)
        rsid = rd.pop("stop_id", None)
        if rsid:
            routes_by_sid[rsid].append(rd)

    built = []
    for r in rows:
        d = dict(r)
        sid = d["stop_id"]
        sname = (d["stop_name"] or "").strip()
        if not sname:
            continue
        commune = (d.get("commune") or "").strip()
        hay = f"{remove_accents(sname).lower()} {remove_accents(commune).lower()} {str(sid or '').lower()}".strip()
        built.append((hay, {
            "stop_id": sid,
            "stop_name": sname,
            "stop_lat": d["stop_lat"],
            "stop_lon": d["stop_lon"],
            "commune": commune,
            "location_type": d.get("location_type") or "",
        }))

    routes_snapshot = dict(routes_by_sid)
    with _STOPS_MEM_LOCK:
        _STOPS_MEM_INDEX["stops"] = built
        _STOPS_MEM_INDEX["routes_by_sid"] = routes_snapshot
        _STOPS_MEM_INDEX["dirty"] = False
    return built, routes_snapshot


def sync_streets_31_to_db(force=False):
    global _STREETS_SYNCED_SIG
    csv_path = pathlib.Path(STREETS_31_FILE)
    if not csv_path.exists() or not csv_path.is_file():
        with _open_db_conn(timeout=15.0) as conn:
            _ensure_streets_table(conn)
        return 0

    _COMMUNE_STOPS_MEM["loaded_at"] = 0.0
    scope = _get_tousteo_served_scope()
    served_communes = scope["communes"]
    stop_counts = scope["counts"]

    try:
        st = csv_path.stat()
        sig = f"{BAN_FILTER_VERSION}:{len(served_communes)}:{sum(stop_counts.values())}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        sig = f"{BAN_FILTER_VERSION}:unknown"

    with _STREETS_SYNC_LOCK:
        with _open_db_conn(timeout=15.0) as conn:
            _ensure_streets_table(conn)
            cur = conn.cursor()
            if not force and _STREETS_SYNCED_SIG == sig:
                existing_cnt = _row_first(cur.execute("SELECT COUNT(*) FROM ban_streets_31").fetchone(), 0)
                if existing_cnt > 0:
                    return int(existing_cnt)

            meta_row = cur.execute(
                "SELECT value FROM gtfs_ingest_meta WHERE key = ?",
                ("ban_streets_31",),
            ).fetchone()
            prev_sig = _row_first(meta_row, None)
            existing_cnt = _row_first(cur.execute("SELECT COUNT(*) FROM ban_streets_31").fetchone(), 0)

            if not force and prev_sig == sig and existing_cnt > 0:
                _STREETS_SYNCED_SIG = sig
                return int(existing_cnt)

            rows_to_insert = []
            skipped_out_of_network = 0
            min_lat, max_lat, min_lon, max_lon = TOUSTEO_FALLBACK_BBOX

            with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    sname = _clean_spaces(r.get("street_name") or "")
                    if not sname:
                        continue
                    try:
                        lat = float(r.get("lat"))
                        lon = float(r.get("lon"))
                    except (TypeError, ValueError):
                        continue
                    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                        continue

                    commune = _clean_spaces(r.get("commune") or "")
                    ck = _norm_commune_key(commune)

                    if served_communes:
                        if ck not in served_communes:
                            skipped_out_of_network += 1
                            continue
                        c_stops = int(stop_counts.get(ck, 0))
                    else:
                        if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
                            skipped_out_of_network += 1
                            continue
                        c_stops = 0

                    postcode = (r.get("postcode") or "").strip()
                    try:
                        pts = max(1, int(float(r.get("points_count") or 1)))
                    except (TypeError, ValueError):
                        pts = 1
                    rows_to_insert.append((sname, postcode, commune, lat, lon, pts, c_stops))

            if not rows_to_insert:
                return int(existing_cnt)

            if not USE_POSTGRES:
                cur.execute("BEGIN IMMEDIATE")
            try:
                cur.execute("DELETE FROM ban_streets_31")
                cur.executemany(
                    """INSERT INTO ban_streets_31
                       (street_name, postcode, commune, lat, lon, points_count, city_stops_count)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    rows_to_insert,
                )
                if USE_POSTGRES:
                    cur.execute(
                        "INSERT INTO gtfs_ingest_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        ("ban_streets_31", sig),
                    )
                else:
                    cur.execute(
                        "INSERT OR REPLACE INTO gtfs_ingest_meta (key, value) VALUES (?, ?)",
                        ("ban_streets_31", sig),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        _STREETS_SYNCED_SIG = sig
        _STREETS_CACHE.clear()
        _invalidate_streets_mem_index()
        logger.info(
            f"[ban/db] {len(rows_to_insert)} rues Toustéo importées dans ban_streets_31 "
            f"({skipped_out_of_network} hors communes Toustéo ignorées, {len(served_communes)} communes desservies)."
        )
        return len(rows_to_insert)


def load_static_data():
    init_db()
    if USE_POSTGRES:
        with _open_db_conn(timeout=30.0) as lock_conn:
            lock_conn.execute("SELECT pg_advisory_lock(84729101)")
            try:
                _load_static_data_inner()
            finally:
                try:
                    lock_conn.execute("SELECT pg_advisory_unlock(84729101)")
                    lock_conn.commit()
                except Exception:
                    pass
            return
    _load_static_data_inner()

def _load_static_data_inner():
    global DATA_READY
    DATA_READY = False
    stops_routes_sig = ""
    try:
        if os.path.exists(STOPS_FILE) and os.path.exists(ROUTES_FILE):
            stops_routes_sig = (
                f"{os.path.getmtime(STOPS_FILE)}:{os.path.getsize(STOPS_FILE)}|"
                f"{os.path.getmtime(ROUTES_FILE)}:{os.path.getsize(ROUTES_FILE)}"
            )
    except OSError:
        stops_routes_sig = ""

    with _open_db_conn() as conn:
        cur = conn.cursor()
        meta_sr = cur.execute(
            "SELECT value FROM gtfs_ingest_meta WHERE key = ?",
            ("gtfs_stops_routes",),
        ).fetchone()
        prev_sr_sig = _row_first(meta_sr, None)
        force_sr_reload = bool(stops_routes_sig and prev_sr_sig and prev_sr_sig != stops_routes_sig)

        cur.execute("SELECT count(*) FROM stops_info")
        n_stops_db = _row_first(cur.fetchone(), 0)
        if (n_stops_db == 0 or force_sr_reload) and os.path.exists(STOPS_FILE):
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
                    if USE_POSTGRES:
                        execute_batch(
                            cur._cur,
                            """INSERT INTO stops_info
                            (stop_id, stop_code, stop_name, stop_lat, stop_lon, location_type, parent_station, platform_code, wheelchair_boarding, commune)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (stop_id) DO UPDATE SET
                                stop_code = EXCLUDED.stop_code,
                                stop_name = EXCLUDED.stop_name,
                                stop_lat = EXCLUDED.stop_lat,
                                stop_lon = EXCLUDED.stop_lon,
                                location_type = EXCLUDED.location_type,
                                parent_station = EXCLUDED.parent_station,
                                platform_code = EXCLUDED.platform_code,
                                wheelchair_boarding = EXCLUDED.wheelchair_boarding,
                                commune = EXCLUDED.commune""",
                            stops_data,
                            page_size=2000,
                        )
                    else:
                        cur.executemany("""
                            INSERT OR REPLACE INTO stops_info 
                            (stop_id, stop_code, stop_name, stop_lat, stop_lon, location_type, parent_station, platform_code, wheelchair_boarding, commune)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, stops_data)
                conn.commit()
                logger.info("✔ Ingestion des stops terminée !")
                rebuild_commune_stops(conn)
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                logger.error(f"Erreur lors de l'ingestion de stops.txt : {e}")

        cur.execute("SELECT count(*) FROM routes_info")
        n_routes_db = _row_first(cur.fetchone(), 0)
        if (n_routes_db == 0 or force_sr_reload) and os.path.exists(ROUTES_FILE):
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
                    if USE_POSTGRES:
                        execute_batch(
                            cur._cur,
                            """INSERT INTO routes_info
                            (route_id, agency_id, route_short_name, route_long_name, route_color, route_text_color, route_type)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (route_id) DO UPDATE SET
                                agency_id = EXCLUDED.agency_id,
                                route_short_name = EXCLUDED.route_short_name,
                                route_long_name = EXCLUDED.route_long_name,
                                route_color = EXCLUDED.route_color,
                                route_text_color = EXCLUDED.route_text_color,
                                route_type = EXCLUDED.route_type""",
                            routes_data,
                            page_size=2000,
                        )
                    else:
                        cur.executemany("""
                            INSERT OR REPLACE INTO routes_info 
                            (route_id, agency_id, route_short_name, route_long_name, route_color, route_text_color, route_type)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, routes_data)
                conn.commit()
                if stops_routes_sig:
                    if USE_POSTGRES:
                        cur.execute(
                            "INSERT INTO gtfs_ingest_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                            ("gtfs_stops_routes", stops_routes_sig),
                        )
                    else:
                        cur.execute(
                            "INSERT OR REPLACE INTO gtfs_ingest_meta (key, value) VALUES (?, ?)",
                            ("gtfs_stops_routes", stops_routes_sig),
                        )
                    conn.commit()
                logger.info("✔ Ingestion des routes terminée !")
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                logger.error(f"Erreur lors de l'ingestion de routes.txt : {e}")

    with _open_db_conn() as merge_conn:
        merge_similar_stops(merge_conn, max_distance_km=0.5)

    with _open_db_conn() as sr_conn:
        cur = sr_conn.cursor()
        cur.execute("SELECT count(*) FROM stop_routes")
        sr_count = _row_first(cur.fetchone(), 0)
        cur.execute("SELECT count(*) FROM stop_route_directions")
        srd_count = _row_first(cur.fetchone(), 0)
        if sr_count == 0 or srd_count == 0 or force_sr_reload:
            load_stop_routes(sr_conn)
    try:
        _w_t0 = time.perf_counter()
        logger.info("[startup] Pré-chauffage index groupes d'arrêts...")
        _GROUP_IDS_CACHE.clear()
        _all_sids = query_db('SELECT DISTINCT stop_id FROM stops_info')
        for _r in _all_sids:
            _resolve_stop_group_ids(_r['stop_id'])
        logger.info(f"[startup] Index groupes prêt ({len(_all_sids)} arrêts) en {(time.perf_counter()-_w_t0)*1000:.0f} ms")
    except Exception as e:
        logger.warning(f"[startup] Pré-chauffage groupes ignoré: {e}")
    try:
        sync_metro_schedule_to_db(int(time.time()))
    except Exception as e:
        logger.warning(f"[startup] Sync métro ignorée: {e}")
    try:
        sync_streets_31_to_db(force=False)
    except Exception as e:
        logger.warning(f"[startup] Sync rues BAN 31 ignorée: {e}")
    _invalidate_stops_mem_index()
    def _bg_warmup_search_indexes():
        try:
            _w_idx_t0 = time.perf_counter()
            _st_idx, _rt_idx = _get_stops_mem_index()
            _rw_idx = _get_streets_mem_rows()
            logger.info(
                f"[startup] Index recherche mémoire prêts en arrière-plan "
                f"({len(_st_idx)} arrêts, {len(_rw_idx)} rues) en {(time.perf_counter() - _w_idx_t0) * 1000:.0f} ms"
            )
        except Exception as e:
            logger.warning(f"[startup] Pré-chauffage index recherche mémoire ignoré: {e}")

    threading.Thread(target=_bg_warmup_search_indexes, name="tousteo-search-idx-warmup", daemon=True).start()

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

    trip_dir_map = {}
    stop_name_map = {}
    try:
        for r in c.execute("SELECT trip_id, direction_id FROM trip_directions WHERE direction_id IS NOT NULL").fetchall():
            tid_k = r["trip_id"] if isinstance(r, dict) else r[0]
            did_v = r["direction_id"] if isinstance(r, dict) else r[1]
            if tid_k and did_v is not None:
                trip_dir_map[str(tid_k)] = str(did_v).strip()
        for r in c.execute("SELECT stop_id, stop_name FROM stops_info WHERE stop_name IS NOT NULL").fetchall():
            sid_k = r["stop_id"] if isinstance(r, dict) else r[0]
            sn_v = r["stop_name"] if isinstance(r, dict) else r[1]
            if sid_k and sn_v:
                stop_name_map[str(sid_k)] = str(sn_v)
    except Exception:
        pass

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
                direction_id = trip_dir_map.get(trip_id, '')

            raw_updates = tu.get('stop_time_update')
            stop_updates = raw_updates if isinstance(raw_updates, list) else []
            last_stop_id = ''
            if stop_updates and isinstance(stop_updates[-1], dict):
                last_stop_id = str(stop_updates[-1].get('stop_id') or '')

            last_stop_name = stop_name_map.get(last_stop_id, "Terminus inconnu") if last_stop_id else "Terminus inconnu"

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
                if isinstance(arr_time, (int, float)) and arr_time > 0 and isinstance(delay, (int, float)) and abs(delay) >= 12 * 3600:
                    _now = int(time.time())
                    _best_delay = delay
                    _best_diff = abs((arr_time + delay) - _now)
                    for _k in (-2, -1, 1, 2):
                        _cand = delay + (_k * 86400)
                        _diff = abs((arr_time + _cand) - _now)
                        if _diff < _best_diff:
                            _best_diff = _diff
                            _best_delay = _cand
                    delay = _best_delay
                stop_seq = stop.get('stop_sequence', 0)
                parsed_stops.append((trip_id, stop_seq, stop_id, arr_time, delay))

    return parsed_alerts, parsed_trips, parsed_stops

def populate_rt_db(data):
    with _open_db_conn() as conn:
        c = conn.cursor()
        parsed_alerts, parsed_trips, parsed_stops = _parse_gtfs_rt_payload(conn, data)

        existing_alerts_count =_row_first(( c.execute("SELECT COUNT(*) FROM alerts")).fetchone(), 0)
        existing_trips_count =_row_first(( c.execute("SELECT COUNT(*) FROM trips")).fetchone(), 0)

        if not parsed_alerts and not parsed_trips:
            raise ValueError("Flux GTFS-RT vide ou sans entités exploitables (conservation des données existantes).")

        if not USE_POSTGRES:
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
    global _static_loaded
    lock_path = os.path.join(TMP_DIR, "gtfs_rt_refresh.lock")
    with _rt_update_lock, open(lock_path, "a+", encoding="utf-8") as _lf:
        fcntl.flock(_lf.fileno(), fcntl.LOCK_EX)
        if not _static_loaded:
            init_db()
            load_static_data()
            _static_loaded = True

        current_time = time.time()
        cache_fresh = os.path.exists(CACHE_FILE) and (current_time - os.path.getmtime(CACHE_FILE) < CACHE_DURATION)

        with _open_db_conn() as conn:
            db_has_rt = (
                _row_first(conn.execute("SELECT COUNT(*) FROM trips").fetchone(), 0) > 0
                or _row_first(conn.execute("SELECT COUNT(*) FROM alerts").fetchone(), 0) > 0
            )

        if cache_fresh and db_has_rt:
            return

        logger.info("▶ Récupération temps réel en cours...")
        data = None
        from_cache = False

        try:
            data = _fetch_gtfs_rt_with_retry(attempts=3)
            tmp_cache = f"{CACHE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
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

_bg_rt_lock = threading.Lock()
_bg_rt_running = False

def _bg_refresh_gtfs_rt():
    global _bg_rt_running
    try:
        check_and_update_data()
    finally:
        with _bg_rt_lock:
            _bg_rt_running = False

def _trigger_bg_gtfs_rt():
    global _bg_rt_running
    with _bg_rt_lock:
        if _bg_rt_running:
            return
        _bg_rt_running = True
    threading.Thread(target=_bg_refresh_gtfs_rt, daemon=True).start()

@app.before_request
def before_request():
    global _static_loaded
    if not _static_loaded:
        with _rt_update_lock:
            if not _static_loaded:
                _br_t0 = time.perf_counter()
                logger.info("[startup] Initialisation base et données statiques au premier accès...")
                init_db()
                load_static_data()
                _static_loaded = True
                logger.info(f"[startup] Initialisation statique terminée en {(time.perf_counter()-_br_t0):.2f} s — serveur prêt")
    now = time.time()
    cache_expired = (not os.path.exists(CACHE_FILE)) or ((now - os.path.getmtime(CACHE_FILE)) >= CACHE_DURATION)
    if cache_expired:
        _trigger_bg_gtfs_rt()

def _rewrite_pg_no_accent(sql: str) -> str:
    if "NO_ACCENT(" not in sql:
        return sql
    out = []
    pos = 0
    for m in re.finditer(r"NO_ACCENT\(", sql):
        if m.start() < pos:
            continue
        out.append(sql[pos:m.start()])
        idx = m.end()
        depth = 1
        cur = idx
        while cur < len(sql) and depth > 0:
            ch = sql[cur]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            cur += 1
        inner = sql[idx:cur]
        out.append(f"REGEXP_REPLACE(LOWER(TRANSLATE({inner}, 'àâäéèêëîïôöùûüçÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ-–—', 'aaaeeeeiioouucAAAEEEEIIOOUUC   ')), '\\s+', ' ', 'g')")
        pos = cur + 1 if depth == 0 else cur
    out.append(sql[pos:])
    return "".join(out)

def query_db(query, args=(), one=False):
    with _open_db_conn(timeout=10.0) as conn:
        if not USE_POSTGRES:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn._conn.create_function("NO_ACCENT", 1, remove_accents)
        else:
            query = _rewrite_pg_no_accent(query)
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

_GROUP_IDS_CACHE = {}
_STOP_GROUP_INDEX = {"loaded_at": 0.0, "by_id": {}, "by_raw": {}, "by_parent": {}, "by_name": {}, "coords": {}, "merges": []}

def _invalidate_stop_group_index():
    _GROUP_IDS_CACHE.clear()
    _STOP_GROUP_INDEX["loaded_at"] = 0.0
    _invalidate_stops_mem_index()

def _ensure_stop_group_index():
    now_m = time.monotonic()
    if _STOP_GROUP_INDEX["by_id"] and (now_m - _STOP_GROUP_INDEX["loaded_at"]) < 300.0:
        return
    by_id = {}
    by_raw = {}
    by_parent = {}
    by_name = {}
    coords = {}

    for r in query_db("SELECT stop_id, stop_name, stop_lat, stop_lon, location_type, parent_station FROM stops_info"):
        sid = (r['stop_id'] or '').strip()
        if not sid:
            continue
        sname = (r['stop_name'] or '').strip()
        parent = (r['parent_station'] or '').strip()
        ltype = str(r['location_type'] or '').strip()
        c = _parse_stop_coords(r['stop_lat'], r['stop_lon'])
        info = {
            'stop_id': sid,
            'stop_name': sname,
            'parent_station': parent,
            'location_type': ltype,
            'coords': c,
        }
        by_id[sid] = info
        if c is not None:
            coords[sid] = c
        raw_id = sid.replace('stop_point:', '').replace('stop_area:', '')
        if raw_id:
            by_raw.setdefault(raw_id, []).append(sid)
        if parent:
            by_parent.setdefault(parent, []).append(sid)
        if sname:
            by_name.setdefault(sname.lower(), []).append(sid)

    merges_adj = {}
    try:
        has_merges = query_db("SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='stop_merges'" if USE_POSTGRES else "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_merges'", one=True)
        if has_merges:
            for m in query_db("SELECT raw_stop_id, canonical_stop_id FROM stop_merges"):
                a = (m['raw_stop_id'] or '').strip()
                b = (m['canonical_stop_id'] or '').strip()
                if a and b:
                    merges_adj.setdefault(a, set()).add(b)
                    merges_adj.setdefault(b, set()).add(a)
    except Exception as e:
        logger.warning(f"Lecture stop_merges ignoree dans _ensure_stop_group_index: {e}")

    _STOP_GROUP_INDEX["by_id"] = by_id
    _STOP_GROUP_INDEX["by_raw"] = by_raw
    _STOP_GROUP_INDEX["by_parent"] = by_parent
    _STOP_GROUP_INDEX["by_name"] = by_name
    _STOP_GROUP_INDEX["coords"] = coords
    _STOP_GROUP_INDEX["merges"] = merges_adj
    _STOP_GROUP_INDEX["loaded_at"] = now_m
    _GROUP_IDS_CACHE.clear()

def _resolve_stop_group_ids(stop_id):
    if not stop_id:
        return []
    if stop_id in _GROUP_IDS_CACHE:
        return list(_GROUP_IDS_CACHE[stop_id])

    _ensure_stop_group_index()
    by_id = _STOP_GROUP_INDEX["by_id"]
    by_raw = _STOP_GROUP_INDEX["by_raw"]
    by_parent = _STOP_GROUP_INDEX["by_parent"]
    by_name = _STOP_GROUP_INDEX["by_name"]
    coords_map = _STOP_GROUP_INDEX["coords"]
    merges_adj = _STOP_GROUP_INDEX["merges"]

    full_stop_id = f"stop_point:{stop_id}" if not stop_id.startswith('stop_point:') else stop_id
    area_stop_id = f"stop_area:{stop_id}" if not stop_id.startswith('stop_area:') else stop_id
    raw_key = stop_id.replace('stop_point:', '').replace('stop_area:', '')

    stop_info = by_id.get(stop_id) or by_id.get(full_stop_id) or by_id.get(area_stop_id)
    if not stop_info and raw_key in by_raw and by_raw[raw_key]:
        stop_info = by_id.get(by_raw[raw_key][0])

    candidate_ids = []
    if stop_info:
        target_id = stop_info['stop_id']
        sname = stop_info['stop_name']
        parent_id = stop_info['parent_station']
        group_parent = target_id if stop_info['location_type'] == '1' else parent_id
        ref_coords = stop_info['coords']
        if ref_coords is None and group_parent:
            ref_coords = coords_map.get(group_parent)

        matched_sids = {target_id}
        if group_parent:
            matched_sids.add(group_parent)
            matched_sids.update(by_parent.get(group_parent, ()))
        if sname:
            name_matches = by_name.get(sname.lower(), ())
            matched_sids.update(name_matches)
            for ns in name_matches:
                matched_sids.update(by_parent.get(ns, ()))

        for sid in matched_sids:
            info_c = by_id.get(sid)
            if not info_c:
                continue
            r_parent = info_c['parent_station']
            same_station = (
                sid == target_id
                or (group_parent != '' and (sid == group_parent or r_parent == group_parent))
            )
            if same_station:
                candidate_ids.append(sid)
            elif ref_coords is not None:
                cand_coords = info_c['coords']
                if cand_coords is not None and _haversine_km(ref_coords[0], ref_coords[1], cand_coords[0], cand_coords[1]) <= 0.5:
                    candidate_ids.append(sid)

        if target_id and target_id not in candidate_ids:
            candidate_ids.insert(0, target_id)
    else:
        for cand in (full_stop_id, area_stop_id, stop_id):
            if cand in by_id and cand not in candidate_ids:
                candidate_ids.append(cand)
        for sid in by_raw.get(raw_key, ()):
            if sid not in candidate_ids:
                candidate_ids.append(sid)
        for fallback_id in (full_stop_id, area_stop_id, stop_id):
            if fallback_id and fallback_id not in candidate_ids:
                candidate_ids.append(fallback_id)

    merged_set = set(candidate_ids)
    if merges_adj and merged_set:
        frontier = set(merged_set)
        while frontier:
            next_frontier = set()
            for nid in frontier:
                for peer in merges_adj.get(nid, ()):
                    if peer not in merged_set:
                        merged_set.add(peer)
                        next_frontier.add(peer)
            frontier = next_frontier

    ordered = list(dict.fromkeys(candidate_ids + sorted(merged_set)))
    _GROUP_IDS_CACHE[stop_id] = tuple(ordered)
    return list(ordered)

_METRO_WIN_CACHE = {}

def _parse_gtfs_hms_to_ts(hms_str, midnight_ts):
    if '_gtfs_hms_to_ts' in globals():
        try:
            v = _gtfs_hms_to_ts(hms_str, midnight_ts)
            if v is not None:
                return int(v)
        except Exception:
            pass
    s = (hms_str or '').strip()
    parts = s.split(':')
    if len(parts) != 3:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1])
        sec = int(float(parts[2]))
        if m < 0 or m >= 60 or sec < 0 or sec >= 60 or h < 0:
            return None
        return int(midnight_ts) + h * 3600 + m * 60 + sec
    except ValueError:
        return None

_METRO_SYNC_LOCK = threading.Lock()
_METRO_SYNCED_META = {"day_key": None, "st_mtime": None}

def sync_metro_schedule_to_db(ref_ts=None):
    _sync_t0 = time.perf_counter()
    ts_ref = int(ref_ts if ref_ts is not None else time.time())
    lt = time.localtime(ts_ref)
    day_key = f"{lt.tm_year}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"
    logger.info(f"[startup/metro] Synchronisation horaires metro en base pour {day_key}...")
    midnight_struct = time.struct_time((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    midnight_ts = int(time.mktime(midnight_struct))

    if not (os.path.exists(TRIPS_FILE) and os.path.exists(STOP_TIMES_FILE)):
        return 0

    try:
        st_mtime = os.path.getmtime(STOP_TIMES_FILE)
    except OSError:
        st_mtime = 0.0

    with _METRO_SYNC_LOCK:
        if _METRO_SYNCED_META["day_key"] == day_key and _METRO_SYNCED_META["st_mtime"] == st_mtime:
            return 0
        try:
            existing_m = query_db("SELECT COUNT(*) AS cnt FROM metro_schedule WHERE day_key = ?", (day_key,), one=True)
            n_m = (existing_m["cnt"] if isinstance(existing_m, dict) else existing_m[0]) if existing_m else 0
            if n_m > 1000:
                _METRO_SYNCED_META.update({"day_key": day_key, "st_mtime": st_mtime})
                return n_m
        except Exception:
            pass
        _METRO_SYNCED_META.update({"day_key": day_key, "st_mtime": st_mtime})

        metro_routes = {}
        for r in query_db("""
            SELECT route_id,
                   COALESCE(route_short_name, REPLACE(route_id, 'line:', '')) as route_name,
                   COALESCE(route_color, 'e36c0a') as route_color,
                   COALESCE(route_text_color, 'ffffff') as route_text_color
            FROM routes_info
            WHERE route_type = 1
        """):
            metro_routes[r['route_id']] = dict(r)

        if not metro_routes:
            _METRO_SYNCED_META.update({"day_key": day_key, "st_mtime": st_mtime})
            return 0

        stop_names = {}
        for s in query_db("SELECT stop_id, stop_name FROM stops_info"):
            if s['stop_id'] and s['stop_name']:
                stop_names[s['stop_id']] = s['stop_name'].strip()

        metro_trips = {}
        has_clean = '_clean_headsign' in globals()
        try:
            for row in query_db("SELECT trip_id, route_id, direction_id, trip_headsign FROM gtfs_trips"):
                tid = (row['trip_id'] or '').strip()
                rid = (row['route_id'] or '').strip()
                if tid and rid in metro_routes:
                    rinfo = metro_routes[rid]
                    raw_hs = (row['trip_headsign'] or '').strip()
                    hs = _clean_headsign(raw_hs, rinfo['route_name']) if has_clean else raw_hs
                    did = (row['direction_id'] or '').strip()
                    metro_trips[tid] = {
                        'route_id': rid,
                        'route_name': rinfo['route_name'],
                        'route_color': rinfo['route_color'],
                        'route_text_color': rinfo['route_text_color'],
                        'direction_id': did,
                        'headsign': hs,
                    }
        except Exception:
            return 0

        if not metro_trips:
            _METRO_SYNCED_META.update({"day_key": day_key, "st_mtime": st_mtime})
            return 0

        by_trip = defaultdict(list)
        try:
            for row in query_db("SELECT trip_id, stop_id, stop_sequence, arrival_sec, departure_sec FROM gtfs_stop_times"):
                tid = (row['trip_id'] or '').strip()
                if tid not in metro_trips:
                    continue
                sid = (row['stop_id'] or '').strip()
                if not sid:
                    continue
                sec_val = row['arrival_sec'] if row['arrival_sec'] is not None else row['departure_sec']
                if sec_val is None:
                    continue
                ts = int(midnight_ts) + int(sec_val)
                seq = int(row['stop_sequence'] or 0)
                by_trip[tid].append((seq, sid, ts))
        except Exception:
            return 0

        # 1) Déterminer la longueur complète de chaque (ligne, direction)
        max_len_by_rd = defaultdict(int)
        prepared_trips = []
        for tid, st_list in by_trip.items():
            st_list.sort(key=lambda x: x[0])
            if not st_list:
                continue
            tmeta = metro_trips[tid]
            rd_key = (tmeta['route_id'], tmeta['direction_id'])
            if len(st_list) > max_len_by_rd[rd_key]:
                max_len_by_rd[rd_key] = len(st_list)
            prepared_trips.append((tid, tmeta, st_list))

        # 2) Ne garder que les courses complètes (>= 85% des stations) et dédupliquer par course entière
        prepared_trips.sort(key=lambda x: (-len(x[2]), x[2][0][2], x[0]))
        rows_to_insert = []
        last_kept_dep_by_dir = {}

        for tid, tmeta, st_list in prepared_trips:
            rd_key = (tmeta['route_id'], tmeta['direction_id'])
            min_required = max(2, int(max_len_by_rd[rd_key] * 0.85))
            if len(st_list) < min_required:
                continue
            last_name = tmeta['headsign'] or stop_names.get(st_list[-1][1], 'Terminus')
            dir_sig = (tmeta['route_name'], last_name)
            first_ts = int(st_list[0][2])
            prev_ts = last_kept_dep_by_dir.get(dir_sig)
            if prev_ts is not None and abs(first_ts - prev_ts) < 90:
                continue
            last_kept_dep_by_dir[dir_sig] = first_ts
            for seq, sid, ts in st_list:
                sname = stop_names.get(sid) or ('Arrêt ' + sid.replace('stop_point:', ''))
                rows_to_insert.append((
                    day_key, tid, seq, sid, sname, int(ts),
                    tmeta['route_id'], last_name, tmeta['direction_id'],
                    tmeta['route_name'], tmeta['route_color'], tmeta['route_text_color']
                ))

        with _open_db_conn() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM metro_schedule WHERE day_key = ?", (day_key,))
            if rows_to_insert:
                cur.executemany("""
                    INSERT OR REPLACE INTO metro_schedule
                    (day_key, trip_id, stop_sequence, stop_id, stop_name, arrival_time,
                     route_id, last_stop_name, direction_id, route_name, route_color, route_text_color)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, rows_to_insert)
            conn.commit()

        _METRO_SYNCED_META.update({"day_key": day_key, "st_mtime": st_mtime})
        logger.info(f"[startup/metro] {len(rows_to_insert)} lignes metro en base ({day_key}) en {(time.perf_counter()-_sync_t0)*1000:.0f} ms")
        return len(rows_to_insert)

from bisect import bisect_left, bisect_right
_THEO_SCHEDULE_CACHE = {"meta": None, "count": 0, "trip_stops": {}, "departures_by_stop": {}, "dep_ts_by_stop": {}}
_THEO_SCHEDULE_LOCK = threading.Lock() if "threading" in globals() else __import__("threading").Lock()

def _prewarm_theoretical_schedule_async():
    def _worker():
        try:
            # Attend que routes_info soit créée par l'initialisation statique
            for _ in range(60):
                try:
                    init_db()
                    r = query_db("SELECT table_name FROM information_schema.tables WHERE table_name='routes_info'" if USE_POSTGRES else "SELECT name FROM sqlite_master WHERE type='table' AND name='routes_info'", one=True)
                    if r:
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            t0 = time.perf_counter()
            now_ref = int(time.time())
            _load_theoretical_schedule_rows(now_ref, now_ref + 60)
            cnt = int(_THEO_SCHEDULE_CACHE.get("count") or 0)
            logger.info(f"[startup/theo] Cache horaires theoriques prechauffe ({cnt} passages) en {(time.perf_counter()-t0)*1000:.0f} ms")
        except Exception as exc:
            logger.warning(f"[startup/theo] Echec prechauffage cache theorique : {exc}")
    threading.Thread(target=_worker, name="theo-cache-prewarm", daemon=True).start()

def _load_theoretical_schedule_rows(start_ts, end_ts):
    trips_path = TRIPS_FILE if "TRIPS_FILE" in globals() else "/app/data/trips.txt"
    st_path = STOP_TIMES_FILE if "STOP_TIMES_FILE" in globals() else "/app/data/stop_times.txt"
    if not (os.path.exists(trips_path) and os.path.exists(st_path)):
        return []
    try:
        st_mtime = os.path.getmtime(st_path)
    except OSError:
        st_mtime = 0.0

    ts_ref = int(start_ts)
    lt = time.localtime(ts_ref)
    day_key = f"{lt.tm_year}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"
    midnight_struct = time.struct_time((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    midnight_ts = int(time.mktime(midnight_struct))
    meta_key = (day_key, st_mtime)

    with _THEO_SCHEDULE_LOCK:
        if _THEO_SCHEDULE_CACHE["meta"] != meta_key:
            routes_map = {}
            for r in query_db("""
                SELECT route_id,
                       COALESCE(route_short_name, REPLACE(route_id, 'line:', '')) as route_name,
                       COALESCE(route_color, 'e36c0a') as route_color,
                       COALESCE(route_text_color, 'ffffff') as route_text_color
                FROM routes_info
            """):
                routes_map[r["route_id"]] = dict(r)

            stop_names = {}
            for s in query_db("SELECT stop_id, stop_name FROM stops_info"):
                if s["stop_id"] and s["stop_name"]:
                    stop_names[s["stop_id"]] = s["stop_name"].strip()

            trips_map = {}
            has_clean = "_clean_headsign" in globals()
            for row in query_db("SELECT trip_id, route_id, direction_id, trip_headsign FROM gtfs_trips"):
                tid = (row["trip_id"] or "").strip()
                rid = (row["route_id"] or "").strip()
                if tid and rid in routes_map:
                    rinfo = routes_map[rid]
                    raw_hs = (row["trip_headsign"] or "").strip()
                    hs = _clean_headsign(raw_hs, rinfo["route_name"]) if has_clean else raw_hs
                    did = (row["direction_id"] or "").strip()
                    trips_map[tid] = {
                        "route_id": rid,
                        "route_name": rinfo["route_name"],
                        "route_color": rinfo["route_color"],
                        "route_text_color": rinfo["route_text_color"],
                        "direction_id": did,
                        "headsign": hs,
                    }

            by_trip = defaultdict(list)
            for row in query_db("SELECT trip_id, stop_id, stop_sequence, arrival_sec, departure_sec FROM gtfs_stop_times"):
                tid = (row["trip_id"] or "").strip()
                if tid not in trips_map:
                    continue
                sid = (row["stop_id"] or "").strip()
                if not sid:
                    continue
                sec_val = row["arrival_sec"] if row["arrival_sec"] is not None else row["departure_sec"]
                if sec_val is None:
                    continue
                ts = int(midnight_ts) + int(sec_val)
                seq = int(row["stop_sequence"] or 0)
                by_trip[tid].append((seq, sid, int(ts)))

            all_ev = []
            for tid, st_list in by_trip.items():
                st_list.sort(key=lambda x: x[0])
                if not st_list:
                    continue
                tmeta = trips_map[tid]
                last_name = tmeta["headsign"] or stop_names.get(st_list[-1][1], "Terminus")
                for seq, sid, ts in st_list:
                    sname = stop_names.get(sid) or ("Arrêt " + sid.replace("stop_point:", ""))
                    all_ev.append({
                        "trip_id": f"theo_{tid}",
                        "stop_sequence": seq,
                        "stop_id": sid,
                        "stop_name": sname,
                        "arrival_time": ts,
                        "delay": 0,
                        "real_ts": ts,
                        "route_id": tmeta["route_id"],
                        "last_stop_name": last_name,
                        "direction_id": tmeta["direction_id"],
                        "route_name": tmeta["route_name"],
                        "route_color": tmeta["route_color"],
                        "route_text_color": tmeta["route_text_color"],
                        "is_realtime": 0,
                        "source": "gtfs_static",
                    })
            all_ev.sort(key=lambda x: x["real_ts"])
            theo_trip_stops = defaultdict(list)
            theo_dep_by_stop = defaultdict(list)
            for ev in all_ev:
                theo_trip_stops[ev["trip_id"]].append(ev)
                theo_dep_by_stop[ev["stop_id"]].append(ev)
            for t_list in theo_trip_stops.values():
                t_list.sort(key=lambda x: x["stop_sequence"])
                for idx_s, ev in enumerate(t_list):
                    ev["_idx"] = idx_s
            theo_dep_ts_by_stop = {}
            for sid_k, s_list in theo_dep_by_stop.items():
                s_list.sort(key=lambda x: x["real_ts"])
                theo_dep_ts_by_stop[sid_k] = [ev["real_ts"] for ev in s_list]

            _THEO_SCHEDULE_CACHE["meta"] = meta_key
            _THEO_SCHEDULE_CACHE["count"] = len(all_ev)
            _THEO_SCHEDULE_CACHE["trip_stops"] = dict(theo_trip_stops)
            _THEO_SCHEDULE_CACHE["departures_by_stop"] = dict(theo_dep_by_stop)
            _THEO_SCHEDULE_CACHE["dep_ts_by_stop"] = theo_dep_ts_by_stop
        return []

def _get_theoretical_route_index(ref_ts):
    _load_theoretical_schedule_rows(int(ref_ts), int(ref_ts))
    return (
        _THEO_SCHEDULE_CACHE.get("trip_stops") or {},
        _THEO_SCHEDULE_CACHE.get("departures_by_stop") or {},
        _THEO_SCHEDULE_CACHE.get("dep_ts_by_stop") or {},
    )



def _load_metro_schedule_rows(start_ts, end_ts):
    key = (int(start_ts) // 300, int(end_ts) // 300)
    now_m = time.monotonic()
    cached = _METRO_WIN_CACHE.get(key)
    if cached and (now_m - cached[0]) < 60.0:
        return cached[1]
    sync_metro_schedule_to_db(int(time.time()))
    db_rows = query_db("""
        SELECT trip_id, stop_sequence, stop_id, stop_name, arrival_time,
               0 AS delay, arrival_time AS real_ts,
               route_id, last_stop_name, COALESCE(direction_id, '') AS direction_id,
               route_name, COALESCE(route_color, 'e36c0a') AS route_color,
               COALESCE(route_text_color, 'ffffff') AS route_text_color,
               0 AS is_realtime, 'gtfs_schedule' AS source
        FROM metro_schedule
        WHERE arrival_time BETWEEN ? AND ?
        ORDER BY arrival_time ASC
    """, (int(start_ts), int(end_ts)))
    res = [dict(r) for r in db_rows]
    if len(_METRO_WIN_CACHE) > 64:
        _METRO_WIN_CACHE.clear()
    _METRO_WIN_CACHE[key] = (now_m, res)
    return res

_ROUTE_RESULT_CACHE = {}
_ROUTE_RESULT_TTL_SEC = 120.0

@app.route('/api/route')
def api_route():
    from_stop_id = (request.args.get('from_stop_id') or '').strip()
    to_stop_id = (request.args.get('to_stop_id') or '').strip()
    if not from_stop_id or not to_stop_id:
        return jsonify({'error': 'from_stop_id et to_stop_id sont requis'}), 400

    now_ts = int(time.time())
    try:
        depart_ts = int(request.args.get('depart_ts') or (now_ts - 30))
    except ValueError:
        depart_ts = now_ts - 30

    try:
        max_transfers = max(0, min(5, int(request.args.get('max_transfers') or 5)))
    except ValueError:
        max_transfers = 5

    try:
        min_transfer_sec = max(30, min(900, int(request.args.get('min_transfer_sec') or 90)))
    except ValueError:
        min_transfer_sec = 90

    max_window_sec = 240 * 60
    horizon_ts = depart_ts + max_window_sec

    _route_cache_key = (from_stop_id, to_stop_id, depart_ts // 180, max_transfers, min_transfer_sec)
    _now_m_route = time.monotonic()
    _cached_route = _ROUTE_RESULT_CACHE.get(_route_cache_key)
    if _cached_route and (_now_m_route - _cached_route[0]) < _ROUTE_RESULT_TTL_SEC:
        _resp_c = jsonify(_cached_route[1])
        _resp_c.headers['X-Data-Updated-At'] = str(server_updated_at if 'server_updated_at' in globals() else now_ts)
        _resp_c.headers['X-Route-Cache'] = 'HIT'
        return _resp_c

    start_group = set(_resolve_stop_group_ids(from_stop_id) or [from_stop_id])
    dest_group = set(_resolve_stop_group_ids(to_stop_id) or [to_stop_id])

    if not start_group or not dest_group:
        return jsonify({
            'from_stop_id': from_stop_id,
            'to_stop_id': to_stop_id,
            'routes': [],
            'recommended': {'fastest': None, 'fewest_transfers': None, 'same': False}
        })

    if start_group & dest_group:
        return jsonify({
            'from_stop_id': from_stop_id,
            'to_stop_id': to_stop_id,
            'routes': [],
            'recommended': {'fastest': None, 'fewest_transfers': None, 'same': False},
            'note': 'Départ et arrivée identiques'
        })

    _ensure_stop_group_index()
    coords_map = _STOP_GROUP_INDEX["coords"]

    dest_coords = None
    for d_sid in dest_group:
        if d_sid in coords_map:
            dest_coords = coords_map[d_sid]
            break

    def dist_to_dest_km(sid):
        if dest_coords is None or sid not in coords_map:
            return None
        return _haversine_km(coords_map[sid][0], coords_map[sid][1], dest_coords[0], dest_coords[1])

    _theo_loaded = False
    dep_ts_by_stop = None
    rows = []

    if depart_ts > now_ts + 5400:
        trip_stops, departures_by_stop, dep_ts_by_stop = _get_theoretical_route_index(depart_ts)
        _theo_loaded = True
    else:
        rows = query_db("""
            SELECT s.trip_id,
                   s.stop_sequence,
                   s.stop_id,
                   COALESCE(si.stop_name, 'Arrêt ' || REPLACE(s.stop_id, 'stop_point:', '')) as stop_name,
                   s.arrival_time,
                   COALESCE(s.delay, 0) as delay,
                   (s.arrival_time + COALESCE(s.delay, 0)) as real_ts,
                   t.route_id,
                   t.last_stop_name,
                   COALESCE(t.direction_id, '') as direction_id,
                   COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) as route_name,
                   COALESCE(r.route_color, 'e36c0a') as route_color,
                   COALESCE(r.route_text_color, 'ffffff') as route_text_color
            FROM stops s
            JOIN trips t ON s.trip_id = t.trip_id
            LEFT JOIN routes_info r ON t.route_id = r.route_id
            LEFT JOIN stops_info si ON s.stop_id = si.stop_id
            WHERE s.arrival_time > 0
              AND (s.arrival_time + COALESCE(s.delay, 0)) >= ?
              AND (s.arrival_time + COALESCE(s.delay, 0)) <= ?
            ORDER BY s.trip_id, s.stop_sequence ASC
        """, (depart_ts, horizon_ts))
        if not rows:
            trip_stops, departures_by_stop, dep_ts_by_stop = _get_theoretical_route_index(depart_ts)
            _theo_loaded = True

    if _theo_loaded:
        pass
    else:
        _metro_extra = _load_metro_schedule_rows(depart_ts, horizon_ts)
        if _metro_extra:
            rows = list(rows) + _metro_extra
        trip_stops = defaultdict(list)
        departures_by_stop = defaultdict(list)
        for ix in rows:
            item = ix if isinstance(ix, dict) else {k: ix[k] for k in ix.keys()}
            tid = item['trip_id']
            item['_idx'] = len(trip_stops[tid])
            trip_stops[tid].append(item)
            departures_by_stop[item['stop_id']].append(item)

    group_cache = {}

    def expand_group(sid):
        if sid not in group_cache:
            group_cache[sid] = set(_resolve_stop_group_ids(sid) or [sid])
        return group_cache[sid]

    import heapq

    def _make_leg(dep, arr):
        return {
            'trip_id': dep['trip_id'],
            'route_id': dep['route_id'],
            'route_name': dep['route_name'],
            'route_color': dep['route_color'],
            'route_text_color': dep['route_text_color'],
            'direction_id': dep['direction_id'],
            'last_stop_name': dep['last_stop_name'],
            'from_stop_id': dep['stop_id'],
            'from_stop_name': dep['stop_name'],
            'dep_ts': dep['real_ts'],
            'dep_arrival_time': dep['arrival_time'],
            'dep_delay': dep['delay'],
            'to_stop_id': arr['stop_id'],
            'to_stop_name': arr['stop_name'],
            'arr_ts': arr['real_ts'],
            'arr_arrival_time': arr['arrival_time'],
            'arr_delay': arr['delay'],
        }

    start_grp_key = tuple(sorted(start_group))

    def _run_tier(tier_cfg):
        t_win_sec = tier_cfg['window_sec']
        t_max_wait = tier_cfg['max_wait_sec']
        t_detour_0 = tier_cfg['detour_0']
        t_detour_tr = tier_cfg['detour_tr']
        t_max_exp = tier_cfg['max_expansions']
        t_budget = tier_cfg['budget_sec']
        t_per_route = tier_cfg.get('per_route', 3)
        t_max_picked = tier_cfg.get('max_picked', 24)
        t_allow_revisit_line = tier_cfg.get('allow_revisit_line', False)
        t_max_dep_span = min(t_win_sec, 5400 if tier_cfg['name'] == 'fast' else t_win_sec)

        def get_candidate_departures(current_stop_id, earliest_ts, used_routes, is_first_leg, tr_so_far=0):
            grp = expand_group(current_stop_id)
            max_dep = (depart_ts + t_max_dep_span) if is_first_leg else (earliest_ts + t_max_wait)
            raw_cands = []
            for g_sid in grp:
                if dep_ts_by_stop is not None:
                    ts_arr = dep_ts_by_stop.get(g_sid)
                    if not ts_arr:
                        continue
                    i0 = bisect_left(ts_arr, earliest_ts)
                    i1 = bisect_right(ts_arr, max_dep)
                    cands_iter = departures_by_stop[g_sid][i0:i1]
                else:
                    cands_iter = departures_by_stop.get(g_sid, ())
                for st in cands_iter:
                    if st['real_ts'] < earliest_ts or st['real_ts'] > max_dep:
                        continue
                    route_key = (st['route_name'] or st['route_id'] or '').strip()
                    if route_key and route_key in used_routes:
                        if not (t_allow_revisit_line and tr_so_far >= 2):
                            continue
                    t_list = trip_stops.get(st['trip_id'])
                    if not t_list or st['_idx'] >= len(t_list) - 1:
                        continue
                    raw_cands.append(st)

            raw_cands.sort(key=lambda x: x['real_ts'])

            picked = []
            picked_ids = set()
            per_route = defaultdict(int)

            for st in raw_cands:
                if st.get('is_realtime', True):
                    continue
                rk = (st['route_name'] or st['route_id'] or '').strip()
                if per_route[rk] >= t_per_route:
                    continue
                key = (st['trip_id'], st['stop_id'], st['real_ts'])
                if key in picked_ids:
                    continue
                per_route[rk] += 1
                picked_ids.add(key)
                picked.append(st)
                if len(picked) >= 8:
                    break

            for st in raw_cands:
                key = (st['trip_id'], st['stop_id'], st['real_ts'])
                if key in picked_ids:
                    continue
                rk = (st['route_name'] or st['route_id'] or '').strip()
                if per_route[rk] >= t_per_route:
                    continue
                per_route[rk] += 1
                picked_ids.add(key)
                picked.append(st)
                if len(picked) >= t_max_picked:
                    break
            picked.sort(key=lambda x: x['real_ts'])
            return picked

        tier_sols = []
        best_sol_arr = None
        best_arr_by_grp_tr = {}
        heap_seq = 0
        pq = []
        t_start = time.perf_counter()

        def _record_sol(next_legs):
            nonlocal best_sol_arr
            first_dep = next_legs[0]['dep_ts']
            final_arr = next_legs[-1]['arr_ts']
            if (final_arr - first_dep) > t_win_sec:
                return
            if best_sol_arr is None or final_arr < best_sol_arr:
                best_sol_arr = final_arr
            duration_sec = max(0, final_arr - first_dep)
            transfers_count = len(next_legs) - 1
            signature = tuple(
                (
                    (l['route_name'] or '').strip(),
                    remove_accents((l['to_stop_name'] or '').strip())
                )
                for l in next_legs
            )
            tier_sols.append({
                'departure_ts': first_dep,
                'arrival_ts': final_arr,
                'duration_sec': duration_sec,
                'transfers_count': transfers_count,
                'legs': next_legs,
                '_sig': signature,
            })

        def _is_dominated(grp_key, arr_ts, tr_count):
            for prev_tr, prev_ts in best_arr_by_grp_tr.get(grp_key, ()):
                if prev_tr <= tr_count and prev_ts <= arr_ts:
                    return True
            return False

        def _mark_reached(grp_key, arr_ts, tr_count):
            lst = best_arr_by_grp_tr.setdefault(grp_key, [])
            filtered = [(tr, ts) for (tr, ts) in lst if not (tr_count <= tr and arr_ts <= ts)]
            filtered.append((tr_count, arr_ts))
            filtered.sort()
            best_arr_by_grp_tr[grp_key] = filtered[:12]

        for dep in get_candidate_departures(from_stop_id, depart_ts, set(), True, 0):
            t_list = trip_stops[dep['trip_id']]
            dep_idx = dep['_idx']
            dep_real_ts = dep['real_ts']
            curr_dist = dist_to_dest_km(dep['stop_id'])
            rk = (dep['route_name'] or dep['route_id'] or '').strip()
            next_used = ({rk} if rk else set())

            for arr_idx in range(dep_idx + 1, len(t_list)):
                arr = t_list[arr_idx]
                arr_real_ts = arr['real_ts']
                if arr_real_ts <= dep_real_ts:
                    continue
                if (expand_group(arr['stop_id']) & dest_group) and (arr['stop_id'] == dep['stop_id'] or (arr_real_ts - dep_real_ts) < 30):
                    continue
                arr_grp = expand_group(arr['stop_id'])
                is_dest = bool(arr_grp & dest_group)
                next_legs = [_make_leg(dep, arr)]
                if is_dest:
                    _record_sol(next_legs)
                    continue
                if max_transfers >= 1:
                    if curr_dist is not None and t_detour_0 is not None:
                        arr_dist = dist_to_dest_km(arr['stop_id'])
                        if arr_dist is not None and arr_dist > curr_dist + t_detour_0:
                            continue
                    grp_key = tuple(sorted(arr_grp))
                    if grp_key == start_grp_key:
                        continue
                    if _is_dominated(grp_key, arr_real_ts, 0):
                        continue
                    _mark_reached(grp_key, arr_real_ts, 0)
                    heap_seq += 1
                    heapq.heappush(
                        pq,
                        (arr_real_ts, heap_seq, arr['stop_id'], arr_real_ts + min_transfer_sec, next_legs, set(start_group) | arr_grp, next_used)
                    )

        expansions = 0
        while pq:
            if expansions >= t_max_exp or (time.perf_counter() - t_start) >= t_budget:
                break
            if best_sol_arr is not None and pq[0][0] > best_sol_arr + 1200:
                break
            _, _, curr_stop, earliest_ts, legs, visited, used_routes = heapq.heappop(pq)
            tr_so_far = len(legs) - 1
            if tr_so_far >= max_transfers:
                continue

            expansions += 1
            deps = get_candidate_departures(curr_stop, earliest_ts, used_routes, False, tr_so_far)
            for dep in deps:
                t_list = trip_stops[dep['trip_id']]
                dep_idx = dep['_idx']
                dep_real_ts = dep['real_ts']
                curr_dist = dist_to_dest_km(dep['stop_id'])
                rk = (dep['route_name'] or dep['route_id'] or '').strip()
                next_used = set(used_routes) | ({rk} if rk else set())

                for arr_idx in range(dep_idx + 1, len(t_list)):
                    arr = t_list[arr_idx]
                    arr_real_ts = arr['real_ts']
                    if arr_real_ts <= dep_real_ts:
                        continue

                    arr_grp = expand_group(arr['stop_id'])
                    is_dest = bool(arr_grp & dest_group)
                    if arr_grp & visited and not is_dest:
                        continue

                    next_legs = legs + [_make_leg(dep, arr)]
                    if is_dest:
                        _record_sol(next_legs)
                        continue

                    next_tr = len(next_legs) - 1
                    if next_tr < max_transfers:
                        if curr_dist is not None and t_detour_tr is not None and next_tr >= 1:
                            arr_dist = dist_to_dest_km(arr['stop_id'])
                            if arr_dist is not None and arr_dist > curr_dist + t_detour_tr:
                                continue
                        grp_key = tuple(sorted(arr_grp))
                        if _is_dominated(grp_key, arr_real_ts, next_tr):
                            continue
                        _mark_reached(grp_key, arr_real_ts, next_tr)
                        heap_seq += 1
                        heapq.heappush(
                            pq,
                            (arr_real_ts, heap_seq, arr['stop_id'], arr_real_ts + min_transfer_sec, next_legs, set(visited) | arr_grp, next_used)
                        )
        return tier_sols

    tiers = [
        {'name': 'fast',   'window_sec': 90 * 60,  'max_wait_sec': 45 * 60,  'detour_0': 6.0,  'detour_tr': 4.5,  'max_expansions': 1000, 'budget_sec': 0.14, 'per_route': 3, 'max_picked': 20, 'allow_revisit_line': False},
        {'name': 'medium', 'window_sec': 120 * 60, 'max_wait_sec': 60 * 60,  'detour_0': 12.0, 'detour_tr': 10.0, 'max_expansions': 1800, 'budget_sec': 0.22, 'per_route': 4, 'max_picked': 26, 'allow_revisit_line': False},
        {'name': 'wide',   'window_sec': 240 * 60, 'max_wait_sec': 120 * 60, 'detour_0': 28.0, 'detour_tr': 28.0, 'max_expansions': 4000, 'budget_sec': 0.45, 'per_route': 5, 'max_picked': 34, 'allow_revisit_line': True},
    ]

    solutions = []
    for tier in tiers:
        solutions = _run_tier(tier)
        if solutions:
            break

    if not solutions and not _theo_loaded:
        trip_stops, departures_by_stop, dep_ts_by_stop = _get_theoretical_route_index(depart_ts)
        if trip_stops:
            solutions = _run_tier({
                'name': 'theo_wide',
                'window_sec': 240 * 60,
                'max_wait_sec': 120 * 60,
                'detour_0': None,
                'detour_tr': None,
                'max_expansions': 6000,
                'budget_sec': 0.50,
                'per_route': 5,
                'max_picked': 36,
                'allow_revisit_line': True,
            })

    best_by_sig = {}
    for sol in solutions:
        sig = sol['_sig']
        prev = best_by_sig.get(sig)
        key_new = (sol['duration_sec'], sol['arrival_ts'], sol['transfers_count'])
        key_old = (prev['duration_sec'], prev['arrival_ts'], prev['transfers_count']) if prev else None
        if prev is None or key_new < key_old:
            best_by_sig[sig] = sol

    unique_sols = sorted(best_by_sig.values(), key=lambda x: (x['duration_sec'], x['arrival_ts'], x['transfers_count']))

    fastest_route = None
    fewest_route = None
    final_routes = []
    same_best = True

    if unique_sols:
        top_fast = unique_sols[0]
        fastest_route = {k: v for k, v in top_fast.items() if k != '_sig'}
        fastest_route['kind'] = 'fastest'
        fastest_route['rank'] = 1

        by_transfers = sorted(
            unique_sols,
            key=lambda x: (x['transfers_count'], x['duration_sec'], x['arrival_ts'])
        )
        top_fewest = by_transfers[0]

        if top_fewest['_sig'] != top_fast['_sig']:
            same_best = False
            fewest_route = {k: v for k, v in top_fewest.items() if k != '_sig'}
            fewest_route['kind'] = 'fewest_transfers'
            fewest_route['rank'] = 2
            final_routes = [fastest_route, fewest_route]
        else:
            same_best = True
            final_routes = [fastest_route]

    _payload = {
        'from_stop_id': from_stop_id,
        'to_stop_id': to_stop_id,
        'depart_ts': depart_ts,
        'max_transfers': max_transfers,
        'recommended': {
            'fastest': fastest_route,
            'fewest_transfers': fewest_route,
            'same': same_best
        },
        'routes': final_routes
    }
    if len(_ROUTE_RESULT_CACHE) > 2048:
        _ROUTE_RESULT_CACHE.clear()
    _ROUTE_RESULT_CACHE[_route_cache_key] = (time.monotonic(), _payload)
    resp = jsonify(_payload)
    resp.headers['X-Data-Updated-At'] = str(server_updated_at if 'server_updated_at' in globals() else now_ts)
    return resp



_BOOT_INIT_STARTED = False
_BOOT_INIT_LOCK = threading.Lock()

def _boot_initialize_async():
    global _static_loaded
    try:
        with _rt_update_lock:
            if not _static_loaded:
                _t0 = time.perf_counter()
                logger.info("[boot] Démarrage initialisation base, données statiques et métro...")
                init_db()
                load_static_data()
                _static_loaded = True
                logger.info(f"[boot] Initialisation statique terminée en {(time.perf_counter()-_t0):.2f} s")
        try:
            check_and_update_data()
        except Exception as e:
            logger.warning(f"[boot] Mise à jour GTFS-RT initiale ignorée: {e}")
        try:
            _ensure_stop_group_index()
            _now_p = int(time.time())
            _load_metro_schedule_rows(_now_p - 30, _now_p + 240 * 60)
            with app.test_request_context("/api/route?from_stop_id=stop_area:SA_462&to_stop_id=stop_area:SA_1620"):
                api_route()
            logger.info("[boot] Préchauffage cache itinéraires terminé.")
        except Exception as e:
            logger.warning(f"[boot] Préchauffage cache ignoré: {e}")
    except Exception as e:
        logger.error(f"[boot] Erreur initialisation au démarrage: {e}")

def _ensure_boot_thread():
    global _BOOT_INIT_STARTED
    with _BOOT_INIT_LOCK:
        if not _BOOT_INIT_STARTED:
            _BOOT_INIT_STARTED = True
            threading.Thread(target=_boot_initialize_async, daemon=True).start()

if os.environ.get("GUNICORN_PRELOAD") == "1":
    _boot_initialize_async()
    _now_warm = int(time.time())
    try:
        _load_theoretical_schedule_rows(_now_warm, _now_warm + 60)
        logger.info(f"[startup/theo] Cache horaires theoriques prechauffe ({int(_THEO_SCHEDULE_CACHE.get('count') or 0)} passages) dans le master")
    except Exception as _e:
        logger.warning(f"[startup/theo] Prechauffage master ignore: {_e}")
else:
    _ensure_boot_thread()

@app.route("/")
def index():
    return render_template("index.html", gotify_enabled=GOTIFY_VALID)


import hashlib

def _serve_cached_web_asset(rel_filename, mimetype, max_age=86400):
    import gzip
    base_dir = pathlib.Path(__file__).resolve().parent
    target = None
    for folder in (base_dir, base_dir / "static", base_dir / "templates"):
        cand = folder / rel_filename
        if cand.exists() and cand.is_file():
            target = cand
            break
    if target is None:
        return ("Not Found", 404)

    try:
        cur_mtime = target.stat().st_mtime
    except OSError:
        cur_mtime = 0
    cache_entry = MINIFIED_ASSET_CACHE.get(str(target))
    if isinstance(cache_entry, tuple) and len(cache_entry) == 4 and cache_entry[0] == cur_mtime:
        _, body_bytes, gz_bytes, etag = cache_entry
    else:
        raw_txt = target.read_text(encoding="utf-8")
        out_txt = _minify_css_text(raw_txt) if target.suffix.lower() == ".css" else raw_txt
        body_bytes = out_txt.encode("utf-8")
        gz_cand = gzip.compress(body_bytes, compresslevel=6) if len(body_bytes) >= 500 else None
        gz_bytes = gz_cand if (gz_cand is not None and len(gz_cand) < len(body_bytes)) else None
        etag = '"' + hashlib.md5(body_bytes).hexdigest() + '"'
        MINIFIED_ASSET_CACHE[str(target)] = (cur_mtime, body_bytes, gz_bytes, etag)

    if request.headers.get("If-None-Match") == etag:
        resp_304 = app.response_class(status=304)
        resp_304.headers["ETag"] = etag
        resp_304.headers["Cache-Control"] = f"public, max-age={max_age}"
        return resp_304

    accept_enc = request.headers.get("Accept-Encoding", "")
    if gz_bytes is not None and "gzip" in accept_enc.lower():
        resp = app.response_class(gz_bytes, status=200, mimetype=mimetype)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    else:
        resp = app.response_class(body_bytes, status=200, mimetype=mimetype)
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = f"public, max-age={max_age}"
    return resp

@app.route("/script.js")
def serve_script_js():
    return _serve_cached_web_asset("script.js", "application/javascript; charset=utf-8", max_age=86400)

@app.route("/style.css")
def serve_style_css():
    resp = _serve_cached_web_asset("style.css", "text/css", max_age=86400)
    resp.headers["Content-Type"] = "text/css; charset=utf-8"
    return resp
    
@app.get("/home-logo.webp")
def home_logo():
    return send_from_directory("/app", "home-logo.webp", mimetype="image/webp")

@app.route("/manifest.json")
def serve_manifest_json():
    return _serve_cached_web_asset("manifest.json", "application/manifest+json; charset=utf-8", max_age=3600)

@app.route("/sw.js")
def serve_sw_js():
    base_dir = pathlib.Path(__file__).resolve().parent
    sw_path = None
    for folder in (base_dir, base_dir / "static", base_dir / "templates"):
        cand = folder / "sw.js"
        if cand.exists() and cand.is_file():
            sw_path = cand
            break
    if sw_path is None:
        return ("Not Found", 404)
    sw_txt = _apply_boot_asset_tag(sw_path.read_text(encoding="utf-8"))
    resp = app.response_class(sw_txt.encode("utf-8"), status=200, mimetype="application/javascript; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp

@app.route("/logo.png")
def serve_logo_png():
    if os.path.exists("/app/logo.png"):
        return send_from_directory("/app", "logo.png", mimetype="image/png")
    gen_png = "/app_tmp/logo_fallback.png"
    if os.path.exists("/app/logo.webp"):
        if not os.path.exists(gen_png):
            try:
                from PIL import Image
                os.makedirs(os.path.dirname(gen_png), exist_ok=True)
                with Image.open("/app/logo.webp") as im:
                    im.convert("RGBA").save(gen_png, format="PNG")
            except Exception:
                gen_png = ""
        if gen_png and os.path.exists(gen_png):
            return send_from_directory("/app_tmp", "logo_fallback.png", mimetype="image/png")
        return send_from_directory("/app", "logo.webp", mimetype="image/webp")
    return ("Not Found", 404)

_ALERTS_CACHE = {"ts": 0.0, "payload": None}
_ALERTS_TTL_SEC = 20.0

@app.route("/api/alerts")
def api_alerts():
    _now_m = time.monotonic()
    if _ALERTS_CACHE["payload"] is not None and (_now_m - _ALERTS_CACHE["ts"]) < _ALERTS_TTL_SEC:
        resp = jsonify(_ALERTS_CACHE["payload"])
        resp.headers["X-Data-Updated-At"] = str(int(time.time()))
        return resp
    routes_map = {}
    try:
        for r in query_db("SELECT route_id, route_short_name, route_color, route_text_color FROM routes_info"):
            routes_map[r["route_id"]] = dict(r)
    except Exception:
        pass

    out = []
    try:
        rows = query_db("SELECT id, route_id, header, description, severity FROM alerts ORDER BY severity DESC, id ASC")
        for r in rows:
            d = dict(r)
            rid = d.get("route_id") or "Global"
            rinfo = routes_map.get(rid, {})
            rname = rinfo.get("route_short_name") or ("Global" if rid == "Global" else rid.replace("line:", ""))
            out.append({
                "id": d.get("id"),
                "route_id": rid,
                "route_name": rname,
                "route_color": rinfo.get("route_color") or "e36c0a",
                "route_text_color": rinfo.get("route_text_color") or "ffffff",
                "header": d.get("header") or "Info",
                "description": d.get("description") or "",
                "severity": d.get("severity") or 0,
            })
    except Exception:
        pass

    _ALERTS_CACHE["ts"] = time.monotonic()
    _ALERTS_CACHE["payload"] = out
    resp = jsonify(out)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp

_STOP_ROUTES_CACHE = {}
_STOP_ROUTES_TTL_SEC = 60.0

@app.route("/api/stop_routes/<path:stop_id>")
def api_stop_routes(stop_id):
    grp_ids = list(_resolve_stop_group_ids(stop_id) or [stop_id])
    if stop_id not in grp_ids:
        grp_ids.append(stop_id)
    _sr_key = (stop_id, tuple(grp_ids))
    _sr_now = time.monotonic()
    _sr_hit = _STOP_ROUTES_CACHE.get(_sr_key)
    if _sr_hit and (_sr_now - _sr_hit[0]) < _STOP_ROUTES_TTL_SEC:
        resp = jsonify(_sr_hit[1])
        resp.headers["X-Data-Updated-At"] = str(int(time.time()))
        return resp
    ph = ",".join("?" for _ in grp_ids)
    rows = query_db(f"""
        SELECT DISTINCT r.route_id, r.route_short_name, r.route_long_name,
               COALESCE(r.route_color, 'e36c0a') AS route_color,
               COALESCE(r.route_text_color, 'ffffff') AS route_text_color,
               r.route_type
        FROM stop_routes sr
        JOIN routes_info r ON sr.route_id = r.route_id
        WHERE sr.stop_id IN ({ph})
        ORDER BY r.route_type ASC, r.route_short_name ASC
    """, tuple(grp_ids))
    dirs_by_route = defaultdict(list)
    rids = [r["route_id"] for r in rows if r.get("route_id")]
    if rids:
        rph = ",".join("?" for _ in rids)
        try:
            drows = query_db(f"""
                SELECT route_id, dir_key, headsign, SUM(trip_count) AS cnt
                FROM stop_route_directions
                WHERE stop_id IN ({ph}) AND route_id IN ({rph})
                GROUP BY route_id, dir_key, headsign
                ORDER BY route_id ASC, cnt DESC
            """, tuple(grp_ids) + tuple(rids))
            for x in drows or []:
                if x["headsign"] and len(dirs_by_route[x["route_id"]]) < 2:
                    dirs_by_route[x["route_id"]].append({"dir_key": x["dir_key"], "label": x["headsign"]})
        except Exception:
            pass
    out = []
    for r in rows:
        d = dict(r)
        d["directions"] = dirs_by_route.get(d["route_id"], [])
        out.append(d)
    if len(_STOP_ROUTES_CACHE) > 2048:
        _STOP_ROUTES_CACHE.clear()
    _STOP_ROUTES_CACHE[_sr_key] = (time.monotonic(), out)
    resp = jsonify(out)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp

_STOP_SCHED_CACHE = {}
_STOP_SCHED_TTL_SEC = 15.0



def _compact_theo_item(item):
    if not isinstance(item, dict):
        return item
    d = str(item.get("dir") or "").strip()
    if len(d) > 24:
        d = d[:23].rstrip() + "…"
    out = {
        "r": str(item.get("route_name") or "").strip(),
        "c": str(item.get("route_color") or "e36c0a").lstrip("#"),
        "t": str(item.get("route_text_color") or "ffffff").lstrip("#"),
        "h": str(item.get("time_hm") or "").strip(),
    }
    if item.get("delayed"):
        out["dl"] = 1
    if item.get("next_day"):
        out["nd"] = 1
    if d:
        out["d"] = d
    return out


def _encode_bounded_next_theo_header(theo_list, max_encoded_len=2400, deprioritize_routes=None):
    if not theo_list:
        return None
    # Priorise d'abord les lignes non-RT / hors next_day, puis l'ordre d'origine pour garder les lignes manquantes
    deprio = {str(r).strip().upper() for r in (deprioritize_routes or ()) if str(r).strip()}
    ordered = sorted(
        list(theo_list),
        key=lambda x: (
            1 if (isinstance(x, dict) and str(x.get("route_name") or "").strip().upper() in deprio) else 0,
            1 if (isinstance(x, dict) and x.get("next_day")) else 0,
            0 if (isinstance(x, dict) and not x.get("delayed")) else 1,
            str((isinstance(x, dict) and x.get("time_hm")) or "99:99"),
            str((isinstance(x, dict) and x.get("route_name")) or ""),
        ),
    )
    kept = []
    for item in ordered:
        compact = _compact_theo_item(item)
        candidate = kept + [compact]
        encoded = _url_quote(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")))
        if len(encoded) > max_encoded_len:
            # Tente une version sans direction si le budget est presque plein
            if compact.get("d"):
                compact_no_dir = dict(compact)
                compact_no_dir.pop("d", None)
                candidate_no_dir = kept + [compact_no_dir]
                encoded_no_dir = _url_quote(json.dumps(candidate_no_dir, ensure_ascii=False, separators=(",", ":")))
                if len(encoded_no_dir) <= max_encoded_len:
                    kept = candidate_no_dir
                    continue
            break
        kept = candidate
    if not kept:
        return None
    return _url_quote(json.dumps(kept, ensure_ascii=False, separators=(",", ":")))

def _compute_next_theoretical_by_route(grp_ids):
    if not grp_ids:
        return []
    now_ts = int(time.time())
    lt_now = time.localtime(now_ts)
    now_sec = lt_now.tm_hour * 3600 + lt_now.tm_min * 60 + lt_now.tm_sec
    today_ymd = (lt_now.tm_year, lt_now.tm_mon, lt_now.tm_mday)

    ph = ",".join("?" for _ in grp_ids)
    try:
        route_rows = query_db(f"""
            SELECT DISTINCT r.route_id,
                   COALESCE(r.route_short_name, REPLACE(r.route_id, 'line:', '')) AS route_name,
                   COALESCE(r.route_color, 'e36c0a') AS route_color,
                   COALESCE(r.route_text_color, 'ffffff') AS route_text_color
            FROM stop_routes sr
            JOIN routes_info r ON sr.route_id = r.route_id
            WHERE sr.stop_id IN ({ph})
        """, tuple(grp_ids))
    except Exception:
        return []

    if not route_rows:
        return []

    route_meta = {}
    rids = []
    for r in route_rows:
        rid = r.get("route_id")
        rname = str(r.get("route_name") or "").strip()
        if not rid or not rname:
            continue
        if rid not in route_meta:
            rids.append(rid)
        route_meta[rid] = {
            "route_name": rname,
            "route_color": str(r.get("route_color") or "e36c0a").lstrip("#"),
            "route_text_color": str(r.get("route_text_color") or "ffffff").lstrip("#"),
        }
    if not rids:
        return []

    rph = ",".join("?" for _ in rids)
    has_clean_hs = "_clean_headsign" in globals()

    def _norm_dir(raw_val, rname):
        s = str(raw_val or "").strip()
        if not s:
            return ""
        if has_clean_hs:
            s = _clean_headsign(s, rname) or s
        return s[:48]

    # 1. Temps réel : premier passage à venir par (route_id, direction_norm)
    rt_by_route_dir = {}
    try:
        rt_rows = query_db(f"""
            SELECT t.route_id,
                   COALESCE(t.last_stop_name, '') AS last_stop_name,
                   s.arrival_time,
                   COALESCE(s.delay, 0) AS delay,
                   (s.arrival_time + COALESCE(s.delay, 0)) AS est_ts
            FROM stops s
            JOIN trips t ON s.trip_id = t.trip_id
            WHERE s.stop_id IN ({ph})
              AND t.route_id IN ({rph})
              AND s.arrival_time > 0
              AND (s.arrival_time + COALESCE(s.delay, 0)) >= ?
            ORDER BY est_ts ASC
        """, tuple(grp_ids) + tuple(rids) + (now_ts,))
        for row in (rt_rows or []):
            rid = row.get("route_id")
            if rid not in route_meta:
                continue
            rname = route_meta[rid]["route_name"]
            d_label = _norm_dir(row.get("last_stop_name"), rname)
            d_key = d_label.lower()
            key = (rid, d_key)
            if key in rt_by_route_dir:
                continue
            est_ts = int(row.get("est_ts") or 0)
            if est_ts <= 0:
                continue
            delay_sec = int(row.get("delay") or 0)
            lt_est = time.localtime(est_ts)
            is_next_day = (lt_est.tm_year, lt_est.tm_mon, lt_est.tm_mday) != today_ymd
            rt_by_route_dir[key] = {
                "route_name": rname,
                "route_color": route_meta[rid]["route_color"],
                "route_text_color": route_meta[rid]["route_text_color"],
                "time_hm": f"{lt_est.tm_hour:02d}:{lt_est.tm_min:02d}",
                "delayed": bool(round(delay_sec / 60.0) >= 1),
                "next_day": is_next_day,
                "dir": d_label,
                "_sort_ts": est_ts,
                "_is_rt": True,
            }
    except Exception:
        rt_by_route_dir = {}

    # 2. Théorique GTFS : prochain passage par (route_id, direction_norm)
    theo_later = {}
    theo_earliest = {}
    try:
        st_rows = query_db(f"""
            SELECT gt.route_id,
                   COALESCE(gt.trip_headsign, '') AS trip_headsign,
                   COALESCE(gst.arrival_sec, gst.departure_sec) AS sec_val
            FROM gtfs_stop_times gst
            JOIN gtfs_trips gt ON gst.trip_id = gt.trip_id
            WHERE gst.stop_id IN ({ph})
              AND gt.route_id IN ({rph})
              AND COALESCE(gst.arrival_sec, gst.departure_sec) IS NOT NULL
        """, tuple(grp_ids) + tuple(rids))
        for row in (st_rows or []):
            rid = row.get("route_id")
            sec_val = row.get("sec_val")
            if rid not in route_meta or sec_val is None:
                continue
            rname = route_meta[rid]["route_name"]
            sec_i = int(sec_val)
            d_label = _norm_dir(row.get("trip_headsign"), rname)
            key = (rid, d_label.lower())
            if key not in theo_earliest or sec_i < theo_earliest[key][0]:
                theo_earliest[key] = (sec_i, d_label)
            if sec_i >= now_sec and (key not in theo_later or sec_i < theo_later[key][0]):
                theo_later[key] = (sec_i, d_label)
    except Exception:
        theo_later = {}
        theo_earliest = {}

    by_route_entries = {rid: [] for rid in rids}
    seen_route_names = set()
    for rid in rids:
        rmeta = route_meta[rid]
        rname_key = rmeta["route_name"].upper()
        if rname_key in seen_route_names:
            continue
        seen_route_names.add(rname_key)

        rt_keys = [k for k in rt_by_route_dir.keys() if k[0] == rid]
        if rt_keys:
            for k in rt_keys:
                by_route_entries[rid].append(rt_by_route_dir[k])
            continue

        all_keys = set(k for k in theo_later.keys() if k[0] == rid) | set(k for k in theo_earliest.keys() if k[0] == rid)
        for k in all_keys:
            next_day = False
            if k in theo_later:
                sec_i, d_label = theo_later[k]
            else:
                sec_i, d_label = theo_earliest[k]
                next_day = True
            norm_sec = int(sec_i) % 86400
            hh = (norm_sec // 3600) % 24
            mm = (norm_sec % 3600) // 60
            by_route_entries[rid].append({
                "route_name": rmeta["route_name"],
                "route_color": rmeta["route_color"],
                "route_text_color": rmeta["route_text_color"],
                "time_hm": f"{hh:02d}:{mm:02d}",
                "delayed": False,
                "next_day": next_day,
                "dir": d_label,
                "_sort_ts": (86400 if next_day else 0) + norm_sec,
                "_is_rt": False,
            })

    out = []
    for rid, entries in by_route_entries.items():
        if not entries:
            continue
        entries.sort(key=lambda x: (1 if x.get("next_day") else 0, x.get("_sort_ts", 0), x.get("dir") or ""))
        # Garde jusqu'à 2 directions distinctes par ligne pour préserver la taille du header
        picked = []
        seen_dirs = set()
        for e in entries:
            dk = (e.get("dir") or "").strip().lower()
            if dk in seen_dirs and len(entries) > 1:
                continue
            seen_dirs.add(dk)
            picked.append({
                "route_name": e["route_name"],
                "route_color": e["route_color"],
                "route_text_color": e["route_text_color"],
                "time_hm": e["time_hm"],
                "delayed": e["delayed"],
                "next_day": e["next_day"],
                "dir": e["dir"],
            })
            if len(picked) >= 2:
                break
        out.extend(picked)

    out.sort(key=lambda x: (1 if x.get("next_day") else 0, x.get("time_hm") or "99:99", x.get("route_name") or "", x.get("dir") or ""))
    return out

@app.route("/api/stop_schedules/<path:stop_id>")
def api_stop_schedules(stop_id):
    now_ts = int(time.time())
    horizon_ts = now_ts + 90 * 60
    grp_ids = list(_resolve_stop_group_ids(stop_id) or [stop_id])
    if stop_id not in grp_ids:
        grp_ids.append(stop_id)
    _ss_key = (stop_id, tuple(grp_ids), now_ts // 15)
    _ss_now = time.monotonic()
    _ss_hit = _STOP_SCHED_CACHE.get(_ss_key)
    if _ss_hit and (_ss_now - _ss_hit[0]) < _STOP_SCHED_TTL_SEC:
        _cached_items, _cached_comm, _cached_quais, _cached_theo_hdr = _ss_hit[1]
        _fresh_items = [
            it for it in _cached_items
            if ((it.get("arrival_time") or 0) + (it.get("delay") or 0)) >= now_ts
        ]
        resp = jsonify(_fresh_items)
        resp.headers["X-Data-Updated-At"] = str(now_ts)
        if _cached_comm:
            resp.headers["X-Stop-Commune"] = _cached_comm
        if _cached_quais:
            resp.headers["X-Stop-Quais"] = _cached_quais
        if _cached_theo_hdr:
            resp.headers["X-Next-Theoretical"] = _cached_theo_hdr
        return resp
    placeholders = ",".join("?" for _ in grp_ids)
    items = []
    rt_route_names = set()

    try:
        rows = query_db(f"""
            SELECT s.trip_id,
                   s.stop_sequence,
                   s.stop_id,
                   COALESCE(si.stop_name, 'Arrêt ' || REPLACE(s.stop_id, 'stop_point:', '')) AS stop_name,
                   s.arrival_time,
                   COALESCE(s.delay, 0) AS delay,
                   t.route_id,
                   COALESCE(t.vehicle_id, '') AS vehicle_id,
                   COALESCE(t.last_stop_name, 'Terminus') AS last_stop_name,
                   COALESCE(t.direction_id, '') AS direction_id,
                   COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) AS route_name,
                   COALESCE(r.route_color, 'e36c0a') AS route_color,
                   COALESCE(r.route_text_color, 'ffffff') AS route_text_color
            FROM stops s
            JOIN trips t ON s.trip_id = t.trip_id
            LEFT JOIN routes_info r ON t.route_id = r.route_id
            LEFT JOIN stops_info si ON s.stop_id = si.stop_id
            WHERE s.stop_id IN ({placeholders})
              AND s.arrival_time > 0
              AND (s.arrival_time + COALESCE(s.delay, 0)) BETWEEN ? AND ?
            ORDER BY (s.arrival_time + COALESCE(s.delay, 0)) ASC, s.stop_sequence ASC
            LIMIT 120
        """, (*grp_ids, now_ts, horizon_ts))
        seen_trips = set()
        seen_exact = set()
        seen_vehicles = set()
        for r in rows:
            d = dict(r)
            tid = str(d.get("trip_id") or "").strip()
            if tid:
                if tid in seen_trips:
                    continue
                seen_trips.add(tid)
            veh = str(d.pop("vehicle_id", "") or "").strip()
            real_ts = int(d.get("arrival_time") or 0) + int(d.get("delay") or 0)
            if veh and veh.lower() != "inconnu":
                v_key = (veh, d.get("route_id"), d.get("direction_id"), real_ts // 60)
                if v_key in seen_vehicles:
                    continue
                seen_vehicles.add(v_key)
            ex_key = (
                d.get("route_name"),
                d.get("direction_id"),
                d.get("last_stop_name"),
                int(d.get("arrival_time") or 0),
                int(d.get("delay") or 0),
            )
            if ex_key in seen_exact:
                continue
            seen_exact.add(ex_key)
            d["is_realtime"] = True
            d["source"] = "gtfs_rt"
            if d.get("route_name"):
                rt_route_names.add(str(d["route_name"]).strip().upper())
            items.append(d)
    except Exception:
        pass

    try:
        m_rows = query_db(f"""
            SELECT trip_id,
                   stop_sequence,
                   stop_id,
                   COALESCE(stop_name, 'Arrêt ' || REPLACE(stop_id, 'stop_point:', '')) AS stop_name,
                   arrival_time,
                   0 AS delay,
                   route_id,
                   COALESCE(last_stop_name, 'Terminus') AS last_stop_name,
                   COALESCE(direction_id, '') AS direction_id,
                   COALESCE(route_name, REPLACE(route_id, 'line:', '')) AS route_name,
                   COALESCE(route_color, 'e36c0a') AS route_color,
                   COALESCE(route_text_color, 'ffffff') AS route_text_color
            FROM metro_schedule
            WHERE stop_id IN ({placeholders})
              AND arrival_time BETWEEN ? AND ?
            ORDER BY arrival_time ASC
            LIMIT 60
        """, (*grp_ids, now_ts, horizon_ts))
        seen_metro = set()
        seen_metro_trips = set()
        for r in m_rows:
            d = dict(r)
            rname_up = str(d.get("route_name") or "").strip().upper()
            if rname_up and rname_up in rt_route_names:
                continue
            mtid = str(d.get("trip_id") or "").strip()
            if mtid:
                if mtid in seen_metro_trips:
                    continue
                seen_metro_trips.add(mtid)
            m_key = (d.get("route_name"), d.get("last_stop_name"), int(d.get("arrival_time") or 0) // 60)
            if m_key in seen_metro:
                continue
            seen_metro.add(m_key)
            d["is_realtime"] = False
            d["source"] = "metro_schedule"
            items.append(d)
    except Exception:
        pass

    items.sort(key=lambda x: (x.get("arrival_time") or 0) + (x.get("delay") or 0))
    final_items = items[:60]
    next_theo_list = _compute_next_theoretical_by_route(grp_ids)
    resp = jsonify(final_items)
    resp.headers["X-Data-Updated-At"] = str(now_ts)
    _bounded_theo_hdr = _encode_bounded_next_theo_header(next_theo_list, deprioritize_routes=rt_route_names)
    if _bounded_theo_hdr:
        resp.headers["X-Next-Theoretical"] = _bounded_theo_hdr

    try:
        comm_row = query_db(
            f"SELECT commune FROM stops_info WHERE stop_id IN ({placeholders}) AND commune IS NOT NULL AND TRIM(commune) != '' LIMIT 1",
            tuple(grp_ids),
            one=True,
        )
        if comm_row and comm_row["commune"]:
            resp.headers["X-Stop-Commune"] = _url_quote(str(comm_row["commune"]).strip())
    except Exception:
        pass

    try:
        q_rows = query_db(
            f"SELECT stop_id FROM stops_info WHERE stop_id IN ({placeholders}) AND location_type != '1' ORDER BY stop_id ASC",
            tuple(grp_ids),
        )
        q_ids = [qr["stop_id"] for qr in q_rows if qr["stop_id"]]
        if len(q_ids) == 2:
            resp.headers["X-Stop-Quais"] = _url_quote(json.dumps(q_ids))
    except Exception:
        pass

    if len(_STOP_SCHED_CACHE) > 2048:
        _STOP_SCHED_CACHE.clear()
    _STOP_SCHED_CACHE[_ss_key] = (
        time.monotonic(),
        (final_items, resp.headers.get("X-Stop-Commune"), resp.headers.get("X-Stop-Quais"), _bounded_theo_hdr),
    )
    return resp


def _norm_board_dir_key(raw_val, route_name=""):
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if "_clean_headsign" in globals():
        s = _clean_headsign(s, route_name) or s
    s = remove_accents(s)
    s = re.sub(r"^(direction|dir|vers|terminus)\s*[:\-–—]?\s*", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_board_lines_param(lines_raw):
    out = {}
    for tok in str(lines_raw or "").split(","):
        t = tok.strip()
        if not t:
            continue
        if ":" in t:
            r_part, d_part = t.split(":", 1)
            rk = r_part.strip().upper()
            if rk:
                out[rk] = d_part.strip() or "all"
        else:
            out[t.upper()] = "all"
    return out


_STOP_BOARD_CACHE = {}
_STOP_BOARD_TTL_SEC = 15.0
@app.route("/api/stop_board/<path:stop_id>")
def api_stop_board(stop_id):
    now_ts = int(time.time())
    horizon_ts = now_ts + 90 * 60
    quai_mode = (request.args.get("quai") or "all").strip().lower()
    if quai_mode not in ("all", "q0", "q1"):
        quai_mode = "all"
    lines_map = _parse_board_lines_param(request.args.get("lines") or "")
    try:
        limit = max(1, min(120, int(request.args.get("limit") or 60)))
    except ValueError:
        limit = 60

    grp_ids = list(_resolve_stop_group_ids(stop_id) or [stop_id])
    if stop_id not in grp_ids:
        grp_ids.append(stop_id)
    _sb_key = (stop_id, tuple(grp_ids), quai_mode, tuple(sorted(lines_map.items())), limit, now_ts // 15)
    _sb_now = time.monotonic()
    _sb_hit = _STOP_BOARD_CACHE.get(_sb_key)
    if _sb_hit and (_sb_now - _sb_hit[0]) < _STOP_BOARD_TTL_SEC:
        _c_payload, _c_comm, _c_quais = _sb_hit[1]
        resp = jsonify(_c_payload)
        resp.headers["X-Data-Updated-At"] = str(now_ts)
        resp.headers["X-Board-Cache"] = "HIT"
        if _c_comm:
            resp.headers["X-Stop-Commune"] = _url_quote(_c_comm)
        if _c_quais:
            resp.headers["X-Stop-Quais"] = _url_quote(json.dumps(_c_quais))
        return resp
    placeholders = ",".join("?" for _ in grp_ids)

    commune = ""
    try:
        comm_row = query_db(
            f"SELECT commune FROM stops_info WHERE stop_id IN ({placeholders}) AND commune IS NOT NULL AND TRIM(commune) != '' LIMIT 1",
            tuple(grp_ids),
            one=True,
        )
        if comm_row and comm_row.get("commune"):
            commune = str(comm_row["commune"]).strip()
    except Exception:
        pass

    quais = []
    try:
        q_rows = query_db(
            f"SELECT stop_id FROM stops_info WHERE stop_id IN ({placeholders}) AND location_type != '1' ORDER BY stop_id ASC",
            tuple(grp_ids),
        )
        q_ids = [qr["stop_id"] for qr in (q_rows or []) if qr.get("stop_id")]
        if len(q_ids) == 2:
            quais = q_ids
    except Exception:
        pass

    active_quai_stop_id = None
    if len(quais) == 2:
        if quai_mode == "q0":
            active_quai_stop_id = quais[0]
        elif quai_mode == "q1":
            active_quai_stop_id = quais[1]

    routes_out = []
    dir_labels_by_route = defaultdict(dict)
    try:
        r_rows = query_db(f"""
            SELECT DISTINCT r.route_id, r.route_short_name, r.route_long_name,
                   COALESCE(r.route_color, 'e36c0a') AS route_color,
                   COALESCE(r.route_text_color, 'ffffff') AS route_text_color,
                   r.route_type
            FROM stop_routes sr
            JOIN routes_info r ON sr.route_id = r.route_id
            WHERE sr.stop_id IN ({placeholders})
            ORDER BY r.route_type ASC, r.route_short_name ASC
        """, tuple(grp_ids))
        rids = [r["route_id"] for r in (r_rows or []) if r.get("route_id")]
        dirs_by_rid = defaultdict(list)
        if rids:
            rph = ",".join("?" for _ in rids)
            d_rows = query_db(f"""
                SELECT route_id, dir_key, headsign, SUM(trip_count) AS cnt
                FROM stop_route_directions
                WHERE stop_id IN ({placeholders}) AND route_id IN ({rph})
                GROUP BY route_id, dir_key, headsign
                ORDER BY route_id ASC, cnt DESC
            """, tuple(grp_ids) + tuple(rids))
            for dr in (d_rows or []):
                rid = dr.get("route_id")
                dk = str(dr.get("dir_key") or "").strip()
                hs = str(dr.get("headsign") or "").strip()
                if rid and hs and len(dirs_by_rid[rid]) < 2:
                    dirs_by_rid[rid].append({"dir_key": dk, "label": hs})
        for r in (r_rows or []):
            d = dict(r)
            d_list = dirs_by_rid.get(d["route_id"], [])
            d["directions"] = d_list
            routes_out.append(d)
            r_up = str(d.get("route_short_name") or "").strip().upper()
            if r_up:
                for dl in d_list:
                    dir_labels_by_route[r_up][str(dl["dir_key"])] = _norm_board_dir_key(dl["label"], r_up)
    except Exception:
        pass

    # Réutiliser la logique live/métro de api_stop_schedules via requête ciblée
    live_items = []
    rt_route_names = set()
    try:
        rows = query_db(f"""
            SELECT s.trip_id, s.stop_sequence, s.stop_id,
                   COALESCE(si.stop_name, 'Arrêt ' || REPLACE(s.stop_id, 'stop_point:', '')) AS stop_name,
                   s.arrival_time, COALESCE(s.delay, 0) AS delay, t.route_id,
                   COALESCE(t.vehicle_id, '') AS vehicle_id,
                   COALESCE(t.last_stop_name, 'Terminus') AS last_stop_name,
                   COALESCE(t.direction_id, '') AS direction_id,
                   COALESCE(r.route_short_name, REPLACE(t.route_id, 'line:', '')) AS route_name,
                   COALESCE(r.route_color, 'e36c0a') AS route_color,
                   COALESCE(r.route_text_color, 'ffffff') AS route_text_color
            FROM stops s
            JOIN trips t ON s.trip_id = t.trip_id
            LEFT JOIN routes_info r ON t.route_id = r.route_id
            LEFT JOIN stops_info si ON s.stop_id = si.stop_id
            WHERE s.stop_id IN ({placeholders})
              AND s.arrival_time > 0
              AND (s.arrival_time + COALESCE(s.delay, 0)) BETWEEN ? AND ?
            ORDER BY (s.arrival_time + COALESCE(s.delay, 0)) ASC, s.stop_sequence ASC
            LIMIT 120
        """, (*grp_ids, now_ts, horizon_ts))
        seen_trips, seen_exact, seen_vehicles = set(), set(), set()
        for r in (rows or []):
            d = dict(r)
            tid = str(d.get("trip_id") or "").strip()
            if tid:
                if tid in seen_trips:
                    continue
                seen_trips.add(tid)
            veh = str(d.pop("vehicle_id", "") or "").strip()
            real_ts = int(d.get("arrival_time") or 0) + int(d.get("delay") or 0)
            if veh and veh.lower() != "inconnu":
                vk = (veh, d.get("route_id"), d.get("direction_id"), real_ts // 60)
                if vk in seen_vehicles:
                    continue
                seen_vehicles.add(vk)
            ek = (d.get("route_name"), d.get("direction_id"), d.get("last_stop_name"), int(d.get("arrival_time") or 0), int(d.get("delay") or 0))
            if ek in seen_exact:
                continue
            seen_exact.add(ek)
            d["is_realtime"] = True
            d["source"] = "gtfs_rt"
            if d.get("route_name"):
                rt_route_names.add(str(d["route_name"]).strip().upper())
            live_items.append(d)
    except Exception:
        pass

    try:
        m_rows = query_db(f"""
            SELECT trip_id, stop_sequence, stop_id,
                   COALESCE(stop_name, 'Arrêt ' || REPLACE(stop_id, 'stop_point:', '')) AS stop_name,
                   arrival_time, 0 AS delay, route_id,
                   COALESCE(last_stop_name, 'Terminus') AS last_stop_name,
                   COALESCE(direction_id, '') AS direction_id,
                   COALESCE(route_name, REPLACE(route_id, 'line:', '')) AS route_name,
                   COALESCE(route_color, 'e36c0a') AS route_color,
                   COALESCE(route_text_color, 'ffffff') AS route_text_color
            FROM metro_schedule
            WHERE stop_id IN ({placeholders})
              AND arrival_time BETWEEN ? AND ?
            ORDER BY arrival_time ASC
            LIMIT 60
        """, (*grp_ids, now_ts, horizon_ts))
        seen_m, seen_mt = set(), set()
        for r in (m_rows or []):
            d = dict(r)
            rn_up = str(d.get("route_name") or "").strip().upper()
            if rn_up and rn_up in rt_route_names:
                continue
            mtid = str(d.get("trip_id") or "").strip()
            if mtid:
                if mtid in seen_mt:
                    continue
                seen_mt.add(mtid)
            mk = (d.get("route_name"), d.get("last_stop_name"), int(d.get("arrival_time") or 0) // 60)
            if mk in seen_m:
                continue
            seen_m.add(mk)
            d["is_realtime"] = False
            d["source"] = "metro_schedule"
            live_items.append(d)
    except Exception:
        pass

    live_items.sort(key=lambda x: (x.get("arrival_time") or 0) + (x.get("delay") or 0))

    def _matches_filter(item):
        if active_quai_stop_id and str(item.get("stop_id") or "").strip() != active_quai_stop_id:
            return False
        if not lines_map:
            return True
        rn = str(item.get("route_name") or "").strip().upper()
        mode = lines_map.get(rn)
        if not mode:
            return False
        if mode == "all":
            return True
        row_dir = str(item.get("direction_id") or "").strip()
        row_dest_norm = _norm_board_dir_key(item.get("last_stop_name"), rn)
        target_norm = dir_labels_by_route.get(rn, {}).get(mode) or _norm_board_dir_key(mode, rn)
        if row_dir:
            return row_dir == mode or (target_norm and row_dest_norm == target_norm)
        return bool(target_norm and target_norm in row_dest_norm)

    filtered_live = [it for it in live_items if _matches_filter(it)][:limit]

    theo_all = _compute_next_theoretical_by_route(grp_ids)
    present_by_line = defaultdict(set)
    for it in filtered_live:
        rn = str(it.get("route_name") or "").strip().upper()
        if rn:
            dk = _norm_board_dir_key(it.get("last_stop_name"), rn)
            if dk:
                present_by_line[rn].add(dk)

    missing_theo = []
    for th in theo_all:
        rn = str(th.get("route_name") or "").strip().upper()
        if not rn or not th.get("time_hm"):
            continue
        th_dir_norm = _norm_board_dir_key(th.get("dir"), rn)
        if lines_map:
            mode = lines_map.get(rn)
            if not mode:
                continue
            if mode != "all":
                target_norm = dir_labels_by_route.get(rn, {}).get(mode) or _norm_board_dir_key(mode, rn)
                if target_norm and th_dir_norm != target_norm:
                    continue
        if rn not in present_by_line:
            missing_theo.append(th)
        elif th_dir_norm and th_dir_norm not in present_by_line[rn]:
            missing_theo.append(th)

    payload = {
        "ok": True,
        "stop_id": stop_id,
        "group_ids": grp_ids,
        "commune": commune,
        "quais": quais,
        "active_quai": quai_mode,
        "filters_applied": lines_map,
        "updated_at": now_ts,
        "routes": routes_out,
        "schedules": filtered_live,
        "live_total_before_filter": len(live_items),
        "theoretical_next": theo_all,
        "missing_theoretical": missing_theo,
    }
    if len(_STOP_BOARD_CACHE) > 2048:
        _STOP_BOARD_CACHE.clear()
    _STOP_BOARD_CACHE[_sb_key] = (time.monotonic(), (payload, commune, quais if len(quais) == 2 else None))
    resp = jsonify(payload)
    resp.headers["X-Data-Updated-At"] = str(now_ts)
    resp.headers["X-Board-Cache"] = "MISS"
    if commune:
        resp.headers["X-Stop-Commune"] = _url_quote(commune)
    if len(quais) == 2:
        resp.headers["X-Stop-Quais"] = _url_quote(json.dumps(quais))
    return resp

_SEARCH_STOPS_CACHE = {}
_SEARCH_STOPS_TTL_SEC = 60.0


@app.route("/api/search_streets")
def api_search_streets():
    q = (request.args.get("q") or "").strip()
    if len(remove_accents(q)) < 2:
        return jsonify([])

    q_norm = remove_accents(q)
    now_m = time.monotonic()
    hit = _STREETS_CACHE.get(q_norm)
    if hit and (now_m - hit[0]) < _STREETS_CACHE_TTL_SEC:
        resp = jsonify(hit[1])
        resp.headers["X-Data-Updated-At"] = str(int(time.time()))
        return resp

    q_words = [t for t in q_norm.split(" ") if t]
    rows = []
    try:
        for hay, item in _get_streets_mem_rows():
            if not q_words or all(qw in hay for qw in q_words):
                rows.append({
                    "street_name": item["street_name"],
                    "postcode": item["postcode"],
                    "commune": item["commune"],
                    "lat": item["lat"],
                    "lon": item["lon"],
                    "points_count": item["points_count"],
                    "city_stops_count": item.get("_city_stops", 0),
                })
                if len(rows) >= 70:
                    break
    except Exception:
        rows = []

    query_is_road_type_only = bool(q_words) and all(w in _ROAD_TYPE_WORDS for w in q_words)
    scope = _get_tousteo_served_scope()
    counts_map = scope["counts"]

    scored = []
    for r in rows or []:
        d = dict(r)
        sname = (d.get("street_name") or "").strip()
        commune = (d.get("commune") or "").strip()
        s_norm = remove_accents(sname)
        c_norm = remove_accents(commune)
        hay = f"{s_norm} {c_norm}".strip()
        if q_words and not all(tok in hay for tok in q_words):
            continue

        s_words = [w for w in s_norm.split(" ") if w]
        non_type_words = [w for w in s_words if w not in _ROAD_TYPE_WORDS]
        matched_non_type = any(
            (qw not in _ROAD_TYPE_WORDS) and any(nw.startswith(qw) or qw in nw for nw in non_type_words)
            for qw in q_words
        )

        if query_is_road_type_only:
            type_penalty = 2
        elif not matched_non_type:
            type_penalty = 1
        else:
            type_penalty = 0

        non_type_str = " ".join(non_type_words)
        if s_norm == q_norm or non_type_str == q_norm:
            match_tier = 0
        elif s_norm.startswith(q_norm) or non_type_str.startswith(q_norm):
            match_tier = 1
        elif any(w.startswith(q_norm) for w in non_type_words):
            match_tier = 2
        elif q_norm in s_norm:
            match_tier = 3
        else:
            match_tier = 4

        commune_mentioned = bool(
            c_norm and any(
                len(qw) >= 3 and qw in c_norm and not any(qw in sw for sw in s_words)
                for qw in q_words
            )
        )
        c_stops = int(d.get("city_stops_count") or counts_map.get(_norm_commune_key(commune), 0))
        city_score = -1000000 if commune_mentioned else -c_stops
        pts = int(d.get("points_count") or 1)

        scored.append((type_penalty, match_tier, city_score, -pts, len(s_norm), {
            "street_name": sname,
            "postcode": (d.get("postcode") or "").strip(),
            "commune": commune,
            "lat": d.get("lat"),
            "lon": d.get("lon"),
            "points_count": pts,
        }))

    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
    out = [item for _, _, _, _, _, item in scored[:15]]

    if len(_STREETS_CACHE) > 1024:
        _STREETS_CACHE.clear()
    _STREETS_CACHE[q_norm] = (time.monotonic(), out)

    resp = jsonify(out)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp


@app.route("/api/search_stops")
def api_search_stops():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])
    q_norm = remove_accents(q)
    _sc_now = time.monotonic()
    _sc_hit = _SEARCH_STOPS_CACHE.get(q_norm)
    if _sc_hit and (_sc_now - _sc_hit[0]) < _SEARCH_STOPS_TTL_SEC:
        resp = jsonify(_sc_hit[1])
        resp.headers["X-Data-Updated-At"] = str(int(time.time()))
        return resp

    items = _collect_stop_search_items(q, q_norm)
    if len(_SEARCH_STOPS_CACHE) > 1024:
        _SEARCH_STOPS_CACHE.clear()
    _SEARCH_STOPS_CACHE[q_norm] = (time.monotonic(), items)

    resp = jsonify(items)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp


_SEARCH_COMBINED_CACHE = {}
_SEARCH_COMBINED_TTL_SEC = 60.0

_ROAD_TYPE_WORDS = {
    "route", "routes", "avenue", "avenues", "rue", "rues",
    "boulevard", "boulevards", "bd", "av", "chemin", "chemins",
    "impasse", "impasses", "allee", "allees", "place", "places",
    "cours", "quai", "quais", "voie", "voies", "sentier", "sentiers",
    "square", "passage", "rond", "point", "de", "du", "des", "la", "le", "les", "d", "l",
}


def _score_search_candidate(label, commune, q_norm, q_words, kind, weight=1, city_stops=0):
    l_norm = remove_accents(label or "")
    c_norm = remove_accents(commune or "")
    hay = f"{l_norm} {c_norm}".strip()
    if not l_norm:
        return None
    if q_words and not all(tok in hay for tok in q_words):
        return None

    l_words = [w for w in l_norm.split(" ") if w]
    non_type_words = [w for w in l_words if w not in _ROAD_TYPE_WORDS]
    non_type_str = " ".join(non_type_words)
    query_is_road_type_only = bool(q_words) and all(w in _ROAD_TYPE_WORDS for w in q_words)
    matched_non_type = any(
        (qw not in _ROAD_TYPE_WORDS) and any(nw.startswith(qw) or qw in nw for nw in non_type_words)
        for qw in q_words
    )

    if kind == "street":
        if query_is_road_type_only:
            type_penalty = 2
        elif not matched_non_type:
            type_penalty = 1
        else:
            type_penalty = 0
    else:
        type_penalty = 0

    if l_norm == q_norm or (non_type_str and non_type_str == q_norm):
        match_tier = 0
    elif l_norm.startswith(q_norm) or (non_type_str and non_type_str.startswith(q_norm)):
        match_tier = 1
    elif any(w.startswith(q_norm) for w in non_type_words):
        match_tier = 2
    elif q_norm in l_norm:
        match_tier = 3
    else:
        match_tier = 4

    kind_bias = 0 if kind == "stop" else 1
    commune_mentioned = bool(
        c_norm and any(
            len(qw) >= 3 and qw in c_norm and not any(qw in lw for lw in l_words)
            for qw in q_words
        )
    )
    city_score = -1000000 if commune_mentioned else -int(city_stops or 0)
    pop_score = -min(int(weight or 1), 1000)
    return (type_penalty, match_tier, kind_bias, city_score, pop_score, len(l_norm))
def _collect_stop_search_items(q, q_norm):
    q_words = [t for t in q_norm.lower().split(" ") if t]
    indexed_stops, routes_by_sid = _get_stops_mem_index()

    matched_rows = []
    for hay, st_base in indexed_stops:
        if not q_words or all(qw in hay for qw in q_words):
            matched_rows.append(st_base)
            if len(matched_rows) >= 25:
                break

    if not matched_rows:
        return []

    dedup_entries = []
    seen_by_key = {}
    all_grp_ids = set()

    for d in matched_rows:
        sid = d["stop_id"]
        sname = d["stop_name"]
        commune = d["commune"]
        dedup_key = (
            " ".join(remove_accents(sname).lower().split()),
            " ".join(remove_accents(commune).lower().split()),
        )
        grp_ids = list(_resolve_stop_group_ids(sid) or [sid])
        if sid not in grp_ids:
            grp_ids.append(sid)

        if dedup_key in seen_by_key:
            seen_by_key[dedup_key]["grp_ids"].extend(grp_ids)
        else:
            entry = {
                "kind": "stop",
                "stop_id": sid,
                "stop_name": sname,
                "label": sname,
                "lat": d["stop_lat"],
                "lon": d["stop_lon"],
                "commune": commune,
                "location_type": d["location_type"],
                "routes": [],
                "grp_ids": list(grp_ids),
            }
            seen_by_key[dedup_key] = entry
            dedup_entries.append(entry)
        all_grp_ids.update(grp_ids)

    items = []
    for entry in dedup_entries:
        known_shorts = set()
        merged_routes = []
        for gid in entry.pop("grp_ids", ()):
            for rt in routes_by_sid.get(gid, ()):
                sn = rt.get("route_short_name")
                if sn and sn not in known_shorts and len(merged_routes) < 12:
                    merged_routes.append(rt)
                    known_shorts.add(sn)
        entry["routes"] = merged_routes
        items.append(entry)
    return items


def _collect_street_search_items(q, q_norm):
    try:
        q_words = [t for t in q_norm.lower().split(" ") if t]
        indexed = _get_streets_mem_rows()
        if not q_words:
            return [dict(item) for _, item in indexed[:60]]
        out = []
        for hay, item in indexed:
            if all(qw in hay for qw in q_words):
                out.append(dict(item))
                if len(out) >= 60:
                    break
        return out
    except Exception:
        return []


@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    q_norm = remove_accents(q)
    if len(q_norm) < 2:
        return jsonify([])

    now_m = time.monotonic()
    hit = _SEARCH_COMBINED_CACHE.get(q_norm)
    if hit and (now_m - hit[0]) < _SEARCH_COMBINED_TTL_SEC:
        resp = jsonify(hit[1])
        resp.headers["X-Data-Updated-At"] = str(int(time.time()))
        return resp

    q_words = [t for t in q_norm.split(" ") if t]
    scope = _get_tousteo_served_scope()
    counts_map = scope["counts"]
    ranked = []

    for st in _collect_stop_search_items(q, q_norm):
        c_stops = int(counts_map.get(_norm_commune_key(st.get("commune")), 0))
        score = _score_search_candidate(
            st.get("stop_name"),
            st.get("commune"),
            q_norm,
            q_words,
            "stop",
            weight=len(st.get("routes") or []) * 40 + 20,
            city_stops=c_stops,
        )
        if score is not None:
            ranked.append((score, st))

    for rw in _collect_street_search_items(q, q_norm):
        cs = rw.pop("_city_stops", 0)
        score = _score_search_candidate(
            rw.get("street_name"),
            rw.get("commune"),
            q_norm,
            q_words,
            "street",
            weight=rw.get("points_count") or 1,
            city_stops=cs,
        )
        if score is not None:
            ranked.append((score, rw))

    ranked.sort(key=lambda pair: pair[0])
    combined = [item for _, item in ranked[:20]]

    if len(_SEARCH_COMBINED_CACHE) > 1024:
        _SEARCH_COMBINED_CACHE.clear()
    _SEARCH_COMBINED_CACHE[q_norm] = (time.monotonic(), combined)

    resp = jsonify(combined)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp

@app.route("/api/admin/refresh_static", methods=["POST"])
def api_admin_refresh_static():
    global _static_loaded
    _invalidate_stop_group_index()
    with _METRO_SYNC_LOCK:
        _METRO_SYNCED_META["day_key"] = None
        _METRO_SYNCED_META["st_mtime"] = None
    _METRO_WIN_CACHE.clear()
    with _THEO_SCHEDULE_LOCK:
        _THEO_SCHEDULE_CACHE["meta"] = None
        _THEO_SCHEDULE_CACHE["count"] = 0
        _THEO_SCHEDULE_CACHE["trip_stops"] = {}
        _THEO_SCHEDULE_CACHE["departures_by_stop"] = {}
        _THEO_SCHEDULE_CACHE["dep_ts_by_stop"] = {}
    _STOPS_GEO_CACHE["payload_bytes"] = None
    _STOPS_GEO_CACHE["gz_bytes"] = None
    _STOPS_GEO_CACHE["etag"] = None
    _ROUTE_COLORS_CACHE["map"] = None
    _ROUTE_RESULT_CACHE.clear()
    _STOP_ROUTES_CACHE.clear()
    _STOP_SCHED_CACHE.clear()
    _SEARCH_STOPS_CACHE.clear()
    _invalidate_stops_mem_index()
    _DBG_CHECK_CACHE.clear()
    _DBG_STOPS_CACHE.clear()
    _STREETS_CACHE.clear()
    _invalidate_streets_mem_index()
    _SEARCH_COMBINED_CACHE.clear()

    with _rt_update_lock:
        init_db()
        with _open_db_conn() as gtfs_conn:
            sync_gtfs_files_to_db(gtfs_conn)
        load_static_data()
        sync_streets_31_to_db(force=True)
        _static_loaded = True

    return jsonify({
        "ok": True,
        "refreshed_at": int(time.time()),
        "asset_tag": BOOT_ASSET_TAG,
    })

@app.route("/display")
@app.route("/display/<path:stop_id>")
def display_page(stop_id=None):
    sid = (stop_id or request.args.get("stop_id") or "").strip()
    stop_name = (request.args.get("stop_name") or "").strip()
    if sid and not stop_name:
        try:
            row = query_db(
                "SELECT stop_name FROM stops_info WHERE stop_id = ? AND stop_name IS NOT NULL AND TRIM(stop_name) != '' LIMIT 1",
                (sid,),
                one=True,
            )
            if row:
                d = dict(row)
                stop_name = (d.get("stop_name") or "").strip()
        except Exception:
            pass
    if not stop_name:
        stop_name = f"Arrêt {sid}" if sid else "Panneau d'affichage"
    return render_template(
        "display.html",
        gotify_enabled=GOTIFY_VALID,
        stop_id=sid,
        stop_name=stop_name,
    )


@app.route("/debug")
def debug_page():
    return render_template("debug.html", gotify_enabled=GOTIFY_VALID)


import uuid

_CROWD_ALERT_TTL_SEC = 30 * 60
_CROWD_SPAM_LOCK = threading.Lock()
_CROWD_LAST_BY_KEY = {}

def _ensure_crowd_category_column(conn):
    try:
        if USE_POSTGRES:
            has_tbl = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='crowd_alerts'"
            ).fetchone()
            if not has_tbl:
                return
            has_col = conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='crowd_alerts' AND column_name='category'"
            ).fetchone()
            if not has_col:
                conn.execute("ALTER TABLE crowd_alerts ADD COLUMN category TEXT NOT NULL DEFAULT 'outage'")
        else:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(crowd_alerts)").fetchall()]
            if cols and "category" not in cols:
                conn.execute("ALTER TABLE crowd_alerts ADD COLUMN category TEXT NOT NULL DEFAULT 'outage'")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

_CROWD_TABLES_READY = False

def _ensure_crowd_alerts_table():
    global _CROWD_TABLES_READY
    if _CROWD_TABLES_READY:
        return
    with _open_db_conn(timeout=10.0) as conn:
        _ensure_crowd_category_column(conn)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS crowd_alerts (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                stop_id TEXT NOT NULL,
                stop_name TEXT,
                mode TEXT NOT NULL DEFAULT 'all',
                line TEXT,
                vehicle_ref TEXT,
                confirmations INTEGER NOT NULL DEFAULT 1,
                created_at BIGINT NOT NULL,
                updated_at BIGINT NOT NULL,
                expires_at BIGINT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_crowd_alerts_exp ON crowd_alerts(expires_at)")
        conn.commit()
    _CROWD_TABLES_READY = True


_CROWD_STATS_READY = False

def _ensure_crowd_alert_stats_table():
    global _CROWD_STATS_READY
    if _CROWD_STATS_READY:
        return
    ddl = """
        CREATE TABLE IF NOT EXISTS crowd_alert_stats (
            id SERIAL PRIMARY KEY,
            bucket_hour BIGINT NOT NULL,
            event_type TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'outage',
            mode TEXT,
            line TEXT,
            stop_id TEXT,
            stop_name TEXT,
            delta INTEGER NOT NULL DEFAULT 1
        )
    """ if USE_POSTGRES else """
        CREATE TABLE IF NOT EXISTS crowd_alert_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bucket_hour INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'outage',
            mode TEXT,
            line TEXT,
            stop_id TEXT,
            stop_name TEXT,
            delta INTEGER NOT NULL DEFAULT 1
        )
    """
    with _open_db_conn(timeout=10.0) as conn:
        conn.execute(ddl)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_crowd_stats_bucket ON crowd_alert_stats(bucket_hour)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_crowd_stats_line_cat ON crowd_alert_stats(line, category)")
        conn.commit()
    _CROWD_STATS_READY = True

def _record_crowd_stat(now_ts, event_type, category="outage", mode=None, line=None, stop_id=None, stop_name=None, delta=1):
    try:
        _ensure_crowd_alert_stats_table()
        bucket_hour = int(now_ts) - (int(now_ts) % 3600)
        cat = str(category or "outage").strip().lower()
        if cat not in ("outage", "skipped_stop", "pmr_access"):
            cat = "outage"
        with _open_db_conn(timeout=10.0) as conn:
            conn.execute(
                """
                INSERT INTO crowd_alert_stats
                    (bucket_hour, event_type, category, mode, line, stop_id, stop_name, delta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bucket_hour,
                    str(event_type),
                    cat,
                    (str(mode).strip() if mode else None),
                    (str(line).strip() if line else None),
                    (str(stop_id).strip() if stop_id else None),
                    (str(stop_name).strip() if stop_name else None),
                    int(delta),
                ),
            )
            conn.commit()
    except Exception:
        pass


_CROWD_LAST_PURGE_M = 0.0
_ROUTE_COLORS_CACHE = {"map": None}

def _get_route_colors_map():
    cached = _ROUTE_COLORS_CACHE.get("map")
    if cached is not None:
        return cached
    route_colors = {}
    try:
        for rr in query_db(
            "SELECT route_short_name, COALESCE(NULLIF(TRIM(route_color), ''), 'e36c0a') AS bg, "
            "COALESCE(NULLIF(TRIM(route_text_color), ''), 'ffffff') AS fg "
            "FROM routes_info WHERE route_short_name IS NOT NULL AND TRIM(route_short_name) != ''"
        ):
            sn = (rr["route_short_name"] or "").strip()
            if sn and sn not in route_colors:
                route_colors[sn] = [rr["bg"] or "e36c0a", rr["fg"] or "ffffff"]
    except Exception:
        pass
    if route_colors:
        _ROUTE_COLORS_CACHE["map"] = route_colors
    return route_colors

def _purge_expired_crowd_alerts(now_ts, force=False):
    global _CROWD_LAST_PURGE_M
    _ensure_crowd_alerts_table()
    now_m = time.monotonic()
    if not force and (now_m - _CROWD_LAST_PURGE_M) < 60.0:
        return
    _CROWD_LAST_PURGE_M = now_m
    with _open_db_conn(timeout=10.0) as conn:
        conn.execute("DELETE FROM crowd_alerts WHERE expires_at <= ? OR kind != ?", (int(now_ts), "outage"))
        conn.commit()

def _infer_transport_mode(route_short_name, route_type=None):
    if route_type is not None:
        try:
            rt = int(route_type)
            if rt == 1:
                return "metro"
            if rt == 0:
                return "tram"
            if rt == 3:
                return "bus"
        except (TypeError, ValueError):
            pass
    code = str(route_short_name or "").strip().upper()
    if re.match(r"^T\d+$", code):
        return "tram"
    if code in {"A", "B", "C"}:
        return "metro"
    return "bus"

@app.route("/api/crowd_alerts", methods=["GET"])
def api_crowd_alerts_list():
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    line_q = (request.args.get("line") or "").strip().lower()

    _ensure_stop_group_index()
    coords_map = _STOP_GROUP_INDEX.get("coords") or {}
    by_id = _STOP_GROUP_INDEX.get("by_id") or {}

    rows = query_db("SELECT * FROM crowd_alerts WHERE expires_at > ? ORDER BY updated_at DESC", (now_ts,))
    out = []
    for r in rows or []:
        d = dict(r)
        sid = d["stop_id"]
        grp = _resolve_stop_group_ids(sid) or [sid]
        c = coords_map.get(sid)
        if not c:
            for g in grp:
                if g in coords_map:
                    c = coords_map[g]
                    break
        dist_km = None
        d["stop_lat"] = c[0] if c is not None else None
        d["stop_lon"] = c[1] if c is not None else None

        if line_q:
            raw_lines = [x.strip().lower() for x in (d.get("line") or "").split(",") if x.strip()]
            if line_q not in raw_lines:
                continue

        ref_ts = int(d.get("updated_at") or d.get("created_at") or now_ts)
        d["age_sec"] = max(0, int(now_ts) - ref_ts)
        d["stop_name"] = d.get("stop_name") or (by_id.get(sid, {}).get("stop_name") or sid)
        raw_c = str(d.get("category") or "outage").strip().lower()
        d["category"] = raw_c if raw_c in ("outage", "skipped_stop", "pmr_access") else "outage"
        d["group_ids"] = grp
        d["distance_km"] = dist_km
        d["remaining_sec"] = max(0, int(d["expires_at"]) - now_ts)
        out.append(d)

    route_colors = _get_route_colors_map()

    return jsonify({"ok": True, "alerts": out, "route_colors": route_colors, "now_ts": now_ts})

@app.route("/api/crowd_alerts", methods=["POST"])
def api_crowd_alerts_create():
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    payload = request.get_json(silent=True) or {}
    raw_kind = (payload.get("kind") or "outage").strip().lower()
    if raw_kind != "outage":
        return jsonify({"ok": False, "error": "Seuls les signalements de panne sont autorisés"}), 400
    kind = "outage"
    stop_id = (payload.get("stop_id") or "").strip()
    mode = (payload.get("mode") or "all").strip().lower()
    line = (payload.get("line") or "").strip()
    vehicle_ref = (payload.get("vehicle_ref") or "").strip()[:60]
    raw_cat = str(payload.get("category") or "outage").strip().lower()
    category = raw_cat if raw_cat in ("outage", "skipped_stop", "pmr_access") else "outage"
    if category == "pmr_access":
        line = ""
    if not stop_id:
        return jsonify({"ok": False, "error": "Arrêt requis"}), 400
    if mode not in {"all", "bus", "metro", "tram"}:
        mode = "all"
    if kind == "outage" and not line and category != "pmr_access":
        return jsonify({"ok": False, "error": "Ligne obligatoire pour une panne"}), 400
    if kind == "outage" and mode in {"metro", "tram"}:
        vehicle_ref = ""

    def _parse_lines_ordered(raw_line_str):
        out = []
        seen = set()
        for part in str(raw_line_str or "").split(","):
            tok = part.strip()
            if not tok:
                continue
            key = tok.upper()
            if key not in seen:
                seen.add(key)
                out.append(tok)
        return out

    req_lines = _parse_lines_ordered(line)
    req_lines_norm = ",".join(sorted(x.upper() for x in req_lines))
    dedup_key = f"{kind}|{category}|{stop_id}|{mode}|{req_lines_norm}|{vehicle_ref.lower()}"
    with _CROWD_SPAM_LOCK:
        prev_ts = _CROWD_LAST_BY_KEY.get(dedup_key, 0)
        if now_ts - prev_ts < 5:
            return jsonify({"ok": False, "error": "Signalement déjà pris en compte à l'instant."}), 429
        _CROWD_LAST_BY_KEY[dedup_key] = now_ts

    _ensure_stop_group_index()
    by_id = _STOP_GROUP_INDEX.get("by_id") or {}
    stop_name = (payload.get("stop_name") or "").strip() or (by_id.get(stop_id, {}).get("stop_name") or stop_id)
    exp_ts = now_ts + _CROWD_ALERT_TTL_SEC

    _ensure_crowd_alerts_table()
    with _open_db_conn(timeout=10.0) as conn:
        _ensure_crowd_category_column(conn)
        c = conn.cursor()
        candidates = c.execute(
            """SELECT id, line, confirmations, COALESCE(category, 'outage') AS category
               FROM crowd_alerts
               WHERE kind = ? AND stop_id = ? AND mode = ?
                 AND COALESCE(LOWER(vehicle_ref), '') = LOWER(?)
                 AND expires_at > ?
               ORDER BY updated_at DESC""",
            (kind, stop_id, mode, vehicle_ref, now_ts),
        ).fetchall()

        matched_row = None
        for cand in candidates:
            d_c = dict(cand)
            c_cat = str(d_c.get("category") or "outage").strip().lower()
            if c_cat != category:
                continue
            ex_lines = _parse_lines_ordered(d_c.get("line"))
            ex_set = {x.upper() for x in ex_lines}
            req_set = {x.upper() for x in req_lines}
            if req_set.issubset(ex_set):
                matched_row = (d_c, ex_lines, False)
                break
            if ex_set.issubset(req_set) or (ex_set & req_set):
                merged_lines = list(ex_lines)
                seen_m = {x.upper() for x in merged_lines}
                for rl in req_lines:
                    if rl.upper() not in seen_m:
                        seen_m.add(rl.upper())
                        merged_lines.append(rl)
                matched_row = (d_c, merged_lines, True)
                break

        if matched_row:
            d_ex, final_lines, lines_expanded = matched_row
            alert_id = d_ex["id"]
            new_conf = int(d_ex["confirmations"] or 1) + 1
            new_line_str = ", ".join(final_lines) if final_lines else None
            c.execute(
                "UPDATE crowd_alerts SET line = ?, confirmations = ?, updated_at = ?, expires_at = ? WHERE id = ?",
                (new_line_str, new_conf, now_ts, exp_ts, alert_id),
            )
            _record_crowd_stat(
                now_ts,
                "merged",
                category=category,
                mode=mode,
                line=new_line_str,
                stop_id=stop_id,
                stop_name=stop_name,
                delta=1,
            )
            conn.commit()
            return jsonify({
                "ok": True,
                "id": alert_id,
                "line": new_line_str,
                "confirmations": new_conf,
                "expires_at": exp_ts,
                "merged": True,
                "completed": lines_expanded,
            })

        alert_id = uuid.uuid4().hex[:12]
        c.execute(
            """INSERT INTO crowd_alerts
               (id, kind, stop_id, stop_name, mode, line, vehicle_ref, category, confirmations, created_at, updated_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
            (alert_id, kind, stop_id, stop_name, mode, line or None, vehicle_ref or None, category, now_ts, now_ts, exp_ts),
        )
        conn.commit()

    return jsonify({"ok": True, "id": alert_id, "confirmations": 1, "expires_at": exp_ts, "merged": False}), 201

@app.route("/api/crowd_alerts/<alert_id>/confirm", methods=["POST"])
def api_crowd_alerts_confirm(alert_id):
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    exp_ts = now_ts + _CROWD_ALERT_TTL_SEC
    with _open_db_conn(timeout=10.0) as conn:
        c = conn.cursor()
        row = c.execute("SELECT id, confirmations FROM crowd_alerts WHERE id = ? AND expires_at > ?", (alert_id, now_ts)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Alerte introuvable ou expirée"}), 404
        new_conf = int(dict(row)["confirmations"] or 1) + 1
        c.execute("UPDATE crowd_alerts SET confirmations = ?, updated_at = ?, expires_at = ? WHERE id = ?", (new_conf, now_ts, exp_ts, alert_id))
        conn.commit()
    _record_crowd_stat(now_ts, "confirm", delta=1)
    return jsonify({"ok": True, "id": alert_id, "confirmations": new_conf, "expires_at": exp_ts})

@app.route("/api/crowd_alerts/<alert_id>/resolve", methods=["POST"])
def api_crowd_alerts_resolve(alert_id):
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    with _open_db_conn(timeout=10.0) as conn:
        c = conn.cursor()
        row = c.execute("SELECT id, expires_at FROM crowd_alerts WHERE id = ? AND expires_at > ?", (alert_id, now_ts)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Alerte introuvable ou expirée"}), 404
        exp_old = int(dict(row)["expires_at"] or now_ts)
        rem_sec = max(0, exp_old - now_ts)
        new_rem = rem_sec // 2
        if new_rem < 60:
            c.execute("DELETE FROM crowd_alerts WHERE id = ?", (alert_id,))
            conn.commit()
            return jsonify({"ok": True, "id": alert_id, "resolved": True, "remaining_sec": 0, "ts": now_ts})
        new_exp = now_ts + new_rem
        c.execute("UPDATE crowd_alerts SET expires_at = ?, updated_at = ? WHERE id = ?", (new_exp, now_ts, alert_id))
        conn.commit()
    return jsonify({"ok": True, "id": alert_id, "resolved": False, "remaining_sec": new_rem, "expires_at": new_exp, "ts": now_ts})




@app.route("/api/crowd_alerts/<alert_id>/unconfirm", methods=["POST"])
def api_crowd_alerts_unconfirm(alert_id):
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    with _open_db_conn(timeout=10.0) as conn:
        c = conn.cursor()
        row = c.execute("SELECT id, confirmations FROM crowd_alerts WHERE id = ? AND expires_at > ?", (alert_id, now_ts)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Alerte introuvable ou expirée"}), 404
        new_conf = max(1, int(dict(row)["confirmations"] or 1) - 1)
        c.execute("UPDATE crowd_alerts SET confirmations = ?, updated_at = ? WHERE id = ?", (new_conf, now_ts, alert_id))
        conn.commit()
    return jsonify({"ok": True, "id": alert_id, "confirmations": new_conf, "ts": now_ts})

@app.route("/api/crowd_alerts/<alert_id>/unresolve", methods=["POST"])
def api_crowd_alerts_unresolve(alert_id):
    now_ts = int(time.time())
    _purge_expired_crowd_alerts(now_ts)
    with _open_db_conn(timeout=10.0) as conn:
        c = conn.cursor()
        row = c.execute("SELECT id, expires_at FROM crowd_alerts WHERE id = ? AND expires_at > ?", (alert_id, now_ts)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Alerte introuvable ou expirée"}), 404
        exp_old = int(dict(row)["expires_at"] or now_ts)
        rem_sec = max(0, exp_old - now_ts)
        restored_exp = min(now_ts + _CROWD_ALERT_TTL_SEC, now_ts + rem_sec * 2)
        c.execute("UPDATE crowd_alerts SET expires_at = ?, updated_at = ? WHERE id = ?", (restored_exp, now_ts, alert_id))
        conn.commit()
    return jsonify({"ok": True, "id": alert_id, "expires_at": restored_exp, "ts": now_ts})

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

    title = "Toustéo — Suggestion / Retour"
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



BOOT_ASSET_TAG = f"v{int(time.time())}"

_ASSET_TAG_CACHE = {"ts": 0.0, "tag": BOOT_ASSET_TAG}

def _current_asset_tag() -> str:
    now_m = time.monotonic()
    if (now_m - _ASSET_TAG_CACHE["ts"]) < 5.0:
        return _ASSET_TAG_CACHE["tag"]
    base_dir = pathlib.Path(__file__).resolve().parent
    best = 0
    for rel in ("script.js", "sw.js", "style.css", "templates/style.css", "templates/index.html", "templates/display.html"):
        cand = base_dir / rel
        if cand.exists():
            try:
                best = max(best, int(cand.stat().st_mtime))
            except OSError:
                pass
    tag = f"v{best}" if best > 0 else BOOT_ASSET_TAG
    _ASSET_TAG_CACHE["ts"] = now_m
    _ASSET_TAG_CACHE["tag"] = tag
    return tag

def _apply_boot_asset_tag(text: str) -> str:
    if not text:
        return text
    tag = _current_asset_tag()
    text = re.sub(r"(\?v=)v?[0-9A-Za-z_.-]+", rf"\g<1>{tag}", text)
    text = re.sub(r"(tousteo-)v[0-9A-Za-z_.-]+", rf"\g<1>{tag}", text)
    return text

MINIFIED_ASSET_CACHE = {}

def _minify_css_text(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    src = re.sub(r"\s+", " ", src)
    src = re.sub(r"\s*([{}:;,>~])\s*", r"\1", src)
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
    import gzip
    base_dir = pathlib.Path(__file__).resolve().parent
    # 1. Conversion images en WebP uniquement si manquant ou plus ancien
    try:
        from PIL import Image
        for folder in (base_dir, base_dir / "templates", base_dir / "static"):
            if not folder.exists():
                continue
            for img_path in folder.rglob("*"):
                if img_path.suffix.lower() in {".png", ".jpg", ".jpeg"}:
                    webp_path = img_path.with_suffix(".webp")
                    try:
                        if webp_path.exists() and webp_path.stat().st_mtime >= img_path.stat().st_mtime:
                            continue
                        with Image.open(img_path) as im:
                            im.convert("RGBA").save(webp_path, "WEBP", quality=82, method=6)
                    except Exception:
                        pass
    except Exception:
        pass

    # 2. Pré-chargement JS / CSS en cache mémoire (format tuple identique à _serve_cached_web_asset)
    for folder in (base_dir, base_dir / "templates", base_dir / "static"):
        if not folder.exists():
            continue
        for f in folder.rglob("*"):
            if not f.is_file() or any(part in {".git", "__pycache__", "data"} for part in f.parts):
                continue
            ext = f.suffix.lower()
            if ext not in {".js", ".css"}:
                continue
            try:
                cur_mtime = f.stat().st_mtime
                raw = f.read_text(encoding="utf-8")
                out_txt = _minify_css_text(raw) if ext == ".css" else raw
                body_bytes = out_txt.encode("utf-8")
                gz_cand = gzip.compress(body_bytes, compresslevel=6) if len(body_bytes) >= 500 else None
                gz_bytes = gz_cand if (gz_cand is not None and len(gz_cand) < len(body_bytes)) else None
                etag = '"' + hashlib.md5(body_bytes).hexdigest() + '"'
                MINIFIED_ASSET_CACHE[str(f)] = (cur_mtime, body_bytes, gz_bytes, etag)
            except Exception:
                pass

optimize_startup_assets()


@app.route("/logo.webp")
def serve_logo_webp():
    base_dir = pathlib.Path(__file__).resolve().parent
    for cand, mime in (
        (base_dir / "logo.webp", "image/webp"),
        (base_dir / "templates" / "logo.webp", "image/webp"),
        (base_dir / "static" / "logo.webp", "image/webp"),
        (base_dir / "logo.png", "image/png"),
        (base_dir / "templates" / "logo.png", "image/png"),
        (base_dir / "static" / "logo.png", "image/png"),
    ):
        if cand.exists():
            resp = send_file(str(cand), mimetype=mime, conditional=True)
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
    return ("Not found", 404)



@app.after_request
def _gzip_response(response):
    import gzip
    try:
        if not response.direct_passthrough and response.status_code == 200 and (response.mimetype or "").lower() == "text/html" and "Content-Encoding" not in response.headers:
            html_txt = response.get_data(as_text=True)
            updated_html = _apply_boot_asset_tag(html_txt)
            if updated_html != html_txt:
                response.set_data(updated_html.encode("utf-8"))
                response.headers.pop("Content-Length", None)
    except Exception:
        pass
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

# --- INTERFACE /DEBUG (DIAGNOSTIC ANTI-FAUX-NEGATIF) ---

def _norm_txt(val):
    if not val:
        return ""
    s = unicodedata.normalize("NFKD", str(val))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[-–—]+", " ", s)
    return " ".join(s.strip().split())

def _table_exists(conn, name):
    sql = "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=?" if USE_POSTGRES else "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
    return bool(conn.execute(sql, (name,)).fetchone())

def _resolve_stops_diag(conn, raw_stop):
    ids = []
    if not raw_stop:
        return ids, None, [], []
    try:
        ids = list(_resolve_stop_group_ids(raw_stop) or [])
    except Exception:
        ids = []
    if raw_stop not in ids:
        ids.insert(0, raw_stop)

    seen, clean_ids = set(), []
    for s in ids:
        val = str(s or "").strip()
        if val and val not in seen:
            seen.add(val)
            clean_ids.append(val)

    direct = None
    infos, merges = [], []
    if _table_exists(conn, "stops_info"):
        row = conn.execute("SELECT * FROM stops_info WHERE stop_id = ?", (raw_stop,)).fetchone()
        if row:
            direct = dict(row)
        extra = set(clean_ids)
        if direct and (direct.get("parent_station") or "").strip():
            extra.add(direct["parent_station"].strip())
        for child in conn.execute("SELECT stop_id FROM stops_info WHERE parent_station = ?", (raw_stop,)).fetchall():
            extra.add(child["stop_id"])
        for val in extra:
            if val not in seen:
                seen.add(val)
                clean_ids.append(val)
        if clean_ids:
            ph = ",".join(["?"] * len(clean_ids))
            infos = [dict(r) for r in conn.execute(f"SELECT * FROM stops_info WHERE stop_id IN ({ph})", tuple(clean_ids)).fetchall()]

    if _table_exists(conn, "stop_merges"):
        sset = set(clean_ids) | {raw_stop}
        ph = ",".join(["?"] * len(sset))
        merges = [dict(r) for r in conn.execute(f"SELECT * FROM stop_merges WHERE raw_stop_id IN ({ph}) OR canonical_stop_id IN ({ph})", tuple(sset) + tuple(sset)).fetchall()]

    return clean_ids, direct, infos, merges

def _match_routes_diag(conn, raw_line):
    matched = []
    if not raw_line:
        return matched, []
    q_norm = _norm_txt(raw_line)
    q_clean = q_norm.replace("line:", "").replace("ligne", "").strip()
    if _table_exists(conn, "routes_info"):
        for r in conn.execute("SELECT * FROM routes_info").fetchall():
            d = dict(r)
            rid_n = _norm_txt(d.get("route_id"))
            short_n = _norm_txt(d.get("route_short_name"))
            if short_n == q_norm or short_n == q_clean or rid_n == q_norm or rid_n == f"line:{q_clean}" or (len(q_clean) >= 2 and (q_clean in short_n or q_clean in rid_n)):
                matched.append(d)
    rids = [m["route_id"] for m in matched if m.get("route_id")]
    if not rids:
        cand = raw_line.strip() if raw_line.strip().startswith("line:") else f"line:{raw_line.strip()}"
        rids = [cand, raw_line.strip()]
    return matched, list(dict.fromkeys(x for x in rids if x))

def _inspect_rt_live(route_ids, stop_ids, now_ts=None):
    if now_ts is None:
        now_ts = int(time.time())
    out = {
        "fetched": False,
        "error": None,
        "total_entities": 0,
        "trip_updates_for_line": 0,
        "trip_updates_at_resolved_stops_for_line": 0,
        "future_at_stop": 0,
        "past_at_stop": 0,
        "sample_rt_stops_for_line": [],
        "alerts_for_line_rt": [],
    }
    if not callable(globals().get("_fetch_gtfs_rt_with_retry")):
        return out
    try:
        data = _fetch_gtfs_rt_with_retry(attempts=2)
        ents = data.get("entity") if isinstance(data, dict) else []
        if not isinstance(ents, list):
            ents = []
        out["fetched"], out["total_entities"] = True, len(ents)
        rset, sset = set(route_ids), set(stop_ids)
        for ent in ents:
            if not isinstance(ent, dict):
                continue
            al = ent.get("alert")
            if isinstance(al, dict) and rset:
                for item in (al.get("informed_entity") or []):
                    if isinstance(item, dict) and str(item.get("route_id") or "") in rset:
                        hdr = (((al.get("header_text") or {}).get("translation") or [{}])[0] or {}).get("text") or "Info"
                        out["alerts_for_line_rt"].append({"id": ent.get("id"), "route_id": item.get("route_id"), "header": hdr})
                        break
            tu = ent.get("trip_update")
            if isinstance(tu, dict) and rset and str((tu.get("trip") or {}).get("route_id") or "") in rset:
                out["trip_updates_for_line"] += 1
                hit_any = False
                hit_future = False
                hit_past = False
                for st in (tu.get("stop_time_update") or []):
                    if not isinstance(st, dict):
                        continue
                    sid = str(st.get("stop_id") or "")
                    if sid:
                        if len(out["sample_rt_stops_for_line"]) < 12 and sid not in out["sample_rt_stops_for_line"]:
                            out["sample_rt_stops_for_line"].append(sid)
                        if sset and sid in sset:
                            hit_any = True
                            arr_t = ((st.get("arrival") or {}).get("time")) or ((st.get("departure") or {}).get("time")) or 0
                            try:
                                arr_t = int(arr_t)
                            except (ValueError, TypeError):
                                arr_t = 0
                            if arr_t >= now_ts - 60:
                                hit_future = True
                            elif arr_t > 0:
                                hit_past = True
                if hit_any:
                    out["trip_updates_at_resolved_stops_for_line"] += 1
                if hit_future:
                    out["future_at_stop"] += 1
                elif hit_past:
                    out["past_at_stop"] += 1
    except Exception as e:
        out["error"] = str(e)
    return out

# --- HORAIRES THEORIQUES /DEBUG ---
def _gtfs_sec_to_ts(hms, now_ts):
    parts = str(hms or "").strip().split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    lt = time.localtime(now_ts)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    return int(midnight) + h * 3600 + m * 60 + s

def _check_theoretical_gtfs(route_ids, stop_ids, now_ts):
    res = {"available": False, "upcoming_count": 0, "unique_upcoming_count": 0, "next_times": [], "spaced_times": [], "last_time": None, "error": None}
    if not route_ids or not stop_ids:
        return res
    try:
        lt = time.localtime(now_ts)
        midnight_ts = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst)))
        min_sec = max(0, int(now_ts) - 60 - midnight_ts)
        rph = ",".join(["?"] * len(route_ids))
        sph = ",".join(["?"] * len(stop_ids))
        rows = query_db(f"""
            SELECT COALESCE(gst.arrival_sec, gst.departure_sec) AS sec_val
            FROM gtfs_stop_times gst
            JOIN gtfs_trips gt ON gst.trip_id = gt.trip_id
            WHERE gt.route_id IN ({rph})
              AND gst.stop_id IN ({sph})
              AND COALESCE(gst.arrival_sec, gst.departure_sec) >= ?
            ORDER BY sec_val ASC
        """, tuple(route_ids) + tuple(stop_ids) + (min_sec,))
        upcoming = []
        for row in (rows or []):
            sec = row["sec_val"]
            if sec is None:
                continue
            sec_int = int(sec)
            ts = midnight_ts + sec_int
            disp_h = (sec_int // 3600) % 24
            disp_m = (sec_int % 3600) // 60
            upcoming.append((ts, f"{disp_h:02d}:{disp_m:02d}"))
        unique_times = list(dict.fromkeys(x[1] for x in upcoming))
        spaced, last_kept_ts = [], -999999
        for ts, hm in upcoming:
            if ts - last_kept_ts >= 240:
                if hm not in spaced:
                    spaced.append(hm)
                    last_kept_ts = ts
            if len(spaced) >= 5:
                break
        res["available"] = True
        res["upcoming_count"] = len(upcoming)
        res["unique_upcoming_count"] = len(unique_times)
        res["next_times"] = unique_times[:6]
        res["spaced_times"] = spaced
        res["last_time"] = upcoming[-1][1] if upcoming else None
    except Exception as e:
        res["error"] = str(e)
    return res

_DBG_CHECK_CACHE = {}
_DBG_CHECK_TTL_SEC = 30.0
_DBG_STOPS_CACHE = {}
_DBG_STOPS_TTL_SEC = 60.0

@app.route("/api/debug/check")
def api_debug_check():
    raw_stop = (request.args.get("stop_id") or "").strip()
    raw_line = (request.args.get("line") or "").strip()
    if not raw_stop and not raw_line:
        return jsonify({"ok": False, "error": "Renseigne un arrêt ou une ligne."}), 400
    now_ts = int(time.time())
    _dc_key = (raw_stop, raw_line, now_ts // 30)
    _dc_hit = _DBG_CHECK_CACHE.get(_dc_key)
    if _dc_hit and (time.monotonic() - _dc_hit[0]) < _DBG_CHECK_TTL_SEC:
        return jsonify(_dc_hit[1])
    cache_age_sec = None
    try:
        if os.path.exists(CACHE_FILE):
            cache_age_sec = max(0, int(now_ts - os.path.getmtime(CACHE_FILE)))
    except OSError:
        pass

    with _open_db_conn(timeout=10.0) as conn:
        sids, direct, infos, merges = _resolve_stops_diag(conn, raw_stop)
        matched_routes, rids = _match_routes_diag(conn, raw_line)
        fut, past, trips_line, trips_stop, sr_rows, alerts_db = 0, 0, 0, 0, [], []
        if sids and _table_exists(conn, "stop_routes"):
            ph = ",".join(["?"] * len(sids))
            sr_rows = [dict(r) for r in conn.execute(f"SELECT stop_id, route_id FROM stop_routes WHERE stop_id IN ({ph})", tuple(sids)).fetchall()]
        if rids and _table_exists(conn, "trips"):
            rph = ",".join(["?"] * len(rids))
            trips_line = _row_first(conn.execute(f"SELECT COUNT(*) FROM trips WHERE route_id IN ({rph})", tuple(rids)).fetchone(), 0)
            if sids and _table_exists(conn, "stops"):
                sph = ",".join(["?"] * len(sids))
                trips_stop = _row_first(conn.execute(f"SELECT COUNT(DISTINCT s.trip_id) FROM stops s JOIN trips t ON s.trip_id=t.trip_id WHERE t.route_id IN ({rph}) AND s.stop_id IN ({sph})", tuple(rids) + tuple(sids)).fetchone(), 0)
                fut = _row_first(conn.execute(f"SELECT COUNT(DISTINCT s.trip_id) FROM stops s JOIN trips t ON s.trip_id=t.trip_id WHERE t.route_id IN ({rph}) AND s.stop_id IN ({sph}) AND s.arrival_time >= ?", tuple(rids) + tuple(sids) + (now_ts - 60,)).fetchone(), 0)
                past = _row_first(conn.execute(f"SELECT COUNT(DISTINCT s.trip_id) FROM stops s JOIN trips t ON s.trip_id=t.trip_id WHERE t.route_id IN ({rph}) AND s.stop_id IN ({sph}) AND s.arrival_time > 0 AND s.arrival_time < ?", tuple(rids) + tuple(sids) + (now_ts - 60,)).fetchone(), 0)
        if rids and _table_exists(conn, "alerts"):
            rph = ",".join(["?"] * len(rids))
            alerts_db = [dict(r) for r in conn.execute(f"SELECT id, route_id, header FROM alerts WHERE route_id IN ({rph})", tuple(rids)).fetchall()]

    rt = _inspect_rt_live(rids, sids, now_ts=now_ts)
    theo = _check_theoretical_gtfs(rids, sids, now_ts)
    nb_direct_fut = rt.get("future_at_stop", 0)

    if raw_stop and not infos and not sr_rows:
        status = "appli_id"
        title = "Arrêt non reconnu"
        summary = "Nous n'avons pas trouvé cet arrêt. Recherchez-le directement par son nom dans le premier champ ci-dessus pour sélectionner le bon arrêt."
    elif raw_line and not matched_routes and trips_line == 0 and rt["trip_updates_for_line"] == 0:
        status = "appli_ligne"
        title = "Ligne non reconnue"
        summary = "Aucune ligne Toustéo ne correspond à cette saisie. Vérifiez le numéro ou la lettre de la ligne (ex. : L2, 25, T1)."
    elif raw_stop and raw_line and (fut > 0 or nb_direct_fut > 0):
        status = "ok_donnees"
        title = "Des prochains passages sont bien disponibles"
        if fut == nb_direct_fut:
            summary = f"{fut} bus à venir affiché(s) dans l'application, parfaitement aligné(s) avec le suivi GPS en direct de Toustéo."
        elif fut == 0 and nb_direct_fut > 0:
            summary = f"Toustéo vient tout juste d'annoncer {nb_direct_fut} bus en approche. Il apparaîtra dans l'application d'ici quelques instants (mise à jour automatique toutes les 5 minutes)."
        else:
            age_txt = f" (dernière synchronisation il y a {cache_age_sec}s)" if cache_age_sec is not None else ""
            summary = f"{fut} bus à venir affiché(s) dans l'application{age_txt} et {nb_direct_fut} annoncé(s) en direct par Toustéo. Le léger décalage est normal entre deux mises à jour automatiques (toutes les 5 minutes)."
    elif raw_stop and raw_line and theo.get("unique_upcoming_count", 0) > 0 and nb_direct_fut == 0:
        status = "tousteo_rt"
        title = "Aucun suivi GPS transmis par Toustéo pour le moment"
        summary = "La fiche horaire mentionne des passages possibles (" + ", ".join(theo.get("next_times") or []) + ", selon le jour de la semaine), mais Toustéo ne diffuse actuellement aucune position temps réel pour cet arrêt. L'application n'affiche que les bus réellement confirmés en direct."
    elif raw_stop and raw_line and (trips_line > 0 or rt["trip_updates_for_line"] > 0):
        status = "tousteo_ou_quai"
        title = "La ligne circule, mais aucun passage n'est annoncé à cet arrêt"
        summary = "Des véhicules roulent actuellement sur cette ligne, mais aucun n'est prévu à cet arrêt précis (service partiel, déviation en cours ou fin de service sur cette portion)."
    else:
        th_msg = "Plus aucun passage ne figure sur la fiche horaire jusqu'à ce soir minuit (service terminé)." if theo.get("available") else ""
        status = "tousteo_rt"
        title = "Aucun bus en circulation sur cette ligne actuellement"
        summary = ("Toustéo n'annonce aucun véhicule en route sur cette ligne en ce moment. " + th_msg).strip()

    _dbg_payload = {
        "ok": True,
        "cache_age_sec": cache_age_sec,
        "cache_duration_sec": CACHE_DURATION,
        "query": {"stop_id": raw_stop, "line": raw_line},
        "stop": {"resolved_ids": sids, "direct": direct, "infos": infos, "merges": merges, "stop_routes": sr_rows},
        "line": {"matched_routes": matched_routes, "route_ids": rids, "trips_in_db": trips_line, "trips_at_stop": trips_stop, "future_stops": fut, "past_stops": past, "alerts": alerts_db},
        "rt_live": rt,
        "theoretical": theo,
        "verdict": {"status": status, "title": title, "summary": summary},
    }
    if len(_DBG_CHECK_CACHE) > 512:
        _DBG_CHECK_CACHE.clear()
    _DBG_CHECK_CACHE[_dc_key] = (time.monotonic(), _dbg_payload)
    return jsonify(_dbg_payload)

# --- RECHERCHE ARRETS POUR /DEBUG ---
@app.route("/api/debug/stops")
def api_debug_stops():
    q = (request.args.get("q") or "").strip()
    if len(_norm_txt(q)) < 2:
        return jsonify({"ok": True, "results": []})
    qn = _norm_txt(q)
    _ds_hit = _DBG_STOPS_CACHE.get(qn)
    if _ds_hit and (time.monotonic() - _ds_hit[0]) < _DBG_STOPS_TTL_SEC:
        return jsonify({"ok": True, "results": _ds_hit[1]})
    indexed_stops, _ = _get_stops_mem_index()
    scored = []
    for hay, r in indexed_stops:
        if qn in hay:
            name_n = _norm_txt(r["stop_name"])
            sid = str(r["stop_id"] or "")
            is_area = 0 if (str(r.get("location_type") or "") == "1" or sid.startswith("stop_area:")) else 1
            starts = 0 if name_n.startswith(qn) else 1
            scored.append((is_area, starts, len(name_n), {
                "stop_id": sid,
                "stop_name": r["stop_name"],
                "commune": r.get("commune") or "",
                "is_area": is_area == 0,
            }))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    seen, out = set(), []
    for _, _, _, item in scored:
        key = (item["stop_id"], item["stop_name"])
        if key not in seen:
            seen.add(key)
            out.append(item)
        if len(out) >= 12:
            break
    if len(_DBG_STOPS_CACHE) > 512:
        _DBG_STOPS_CACHE.clear()
    _DBG_STOPS_CACHE[qn] = (time.monotonic(), out)
    return jsonify({"ok": True, "results": out})

# --- ANTI-SPAM GOTIFY /DEBUG ---
_DEBUG_REPORT_LOCK = threading.Lock()
_DEBUG_REPORT_COOLDOWNS = {}
DEBUG_REPORT_COOLDOWN_SEC = 60

@app.route("/api/debug/report", methods=["POST"])
def api_debug_report():
    gotify_url = (os.environ.get("GOTIFY_URL") or "").strip().rstrip("/")
    gotify_token = (os.environ.get("GOTIFY_TOKEN") or "").strip()
    if not gotify_url or not gotify_token:
        return jsonify({"ok": False, "error": "Gotify non configuré sur le serveur."}), 503

    payload = request.get_json(silent=True) or {}
    summary_txt = (payload.get("summary") or "").strip()
    note_txt = (payload.get("note") or "").strip()
    diag_obj = payload.get("diagnostic")

    if not summary_txt and not diag_obj:
        return jsonify({"ok": False, "error": "Rapport vide."}), 400

    q = (diag_obj.get("query") if isinstance(diag_obj, dict) else {}) or {}
    stop_q = (q.get("stop_id") or "?").strip()
    line_q = (q.get("line") or "?").strip()
    search_key = f"{_norm_txt(stop_q)}|{_norm_txt(line_q).replace('line:', '')}"

    now_m = time.monotonic()
    with _DEBUG_REPORT_LOCK:
        expired = [k for k, exp in _DEBUG_REPORT_COOLDOWNS.items() if exp <= now_m]
        for k in expired:
            _DEBUG_REPORT_COOLDOWNS.pop(k, None)
        rem = int(_DEBUG_REPORT_COOLDOWNS.get(search_key, 0) - now_m)
        if rem > 0:
            return jsonify({
                "ok": False,
                "retry_after": rem,
                "error": f"Rapport déjà envoyé pour cette recherche. Patientez {rem} s."
            }), 429

    title = f"Toustéo /debug — Ligne {line_q} @ {stop_q}"
    parts = []
    if note_txt:
        parts.append(f"**Message utilisateur :**\n{note_txt[:100]}")
    if summary_txt:
        parts.append(f"**Résumé :**\n{summary_txt[:1500]}")
    if diag_obj is not None:
        raw_json = json.dumps(diag_obj, ensure_ascii=False, indent=2)
        parts.append(f"**JSON complet :**\n```json\n{raw_json[:28000]}\n```")

    body = "\n\n".join(parts)

    try:
        req = urllib.request.Request(
            f"{gotify_url}/message?token={urllib.parse.quote(gotify_token)}",
            data=json.dumps({
                "title": title,
                "message": body,
                "priority": 5,
                "extras": {"client::display": {"contentType": "text/markdown"}}
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.getcode()
        ok = 200 <= status < 300
        if ok:
            with _DEBUG_REPORT_LOCK:
                _DEBUG_REPORT_COOLDOWNS[search_key] = time.monotonic() + DEBUG_REPORT_COOLDOWN_SEC
        return jsonify({"ok": ok, "cooldown_sec": DEBUG_REPORT_COOLDOWN_SEC})
    except Exception:
        return jsonify({"ok": False, "error": "Échec de l'envoi vers Gotify."}), 502

if "_THEO_PREWARM_STARTED" not in globals() and os.environ.get("GUNICORN_PRELOAD") != "1":
    _THEO_PREWARM_STARTED = True
    _prewarm_theoretical_schedule_async()





_STOPS_GEO_CACHE = {"payload_bytes": None, "gz_bytes": None, "etag": None}
_STOPS_GEO_LOCK = threading.Lock()

@app.route("/api/stops_geo")
def api_stops_geo():
    payload_bytes = _STOPS_GEO_CACHE["payload_bytes"]
    etag = _STOPS_GEO_CACHE["etag"]
    if payload_bytes is None:
        with _STOPS_GEO_LOCK:
            payload_bytes = _STOPS_GEO_CACHE["payload_bytes"]
            etag = _STOPS_GEO_CACHE["etag"]
            if payload_bytes is None:
                rows = query_db("""
                    SELECT stop_id, stop_name, stop_lat, stop_lon
                    FROM stops_info
                    WHERE stop_name IS NOT NULL AND TRIM(stop_name) != ''
                      AND stop_lat IS NOT NULL AND stop_lon IS NOT NULL
                """)
                sr_rows = query_db("""
                    SELECT sr.stop_id,
                           COALESCE(r.route_short_name, REPLACE(sr.route_id, 'line:', '')) AS route_short_name,
                           COALESCE(r.route_color, 'e36c0a') AS route_color,
                           COALESCE(r.route_text_color, 'ffffff') AS route_text_color
                    FROM stop_routes sr
                    JOIN routes_info r ON sr.route_id = r.route_id
                """)
                routes_index = {}
                stop_r_idx = {}
                for rr in sr_rows:
                    key = (rr["route_short_name"] or "", rr["route_color"] or "e36c0a", rr["route_text_color"] or "ffffff")
                    if not key[0]:
                        continue
                    if key not in routes_index:
                        routes_index[key] = len(routes_index)
                    stop_r_idx.setdefault(rr["stop_id"], set()).add(routes_index[key])

                r_list = [[k[0], k[1], k[2]] for k in routes_index.keys()]
                s_list = []
                for r in rows:
                    try:
                        lat = float(r["stop_lat"])
                        lon = float(r["stop_lon"])
                    except (TypeError, ValueError):
                        continue
                    s_list.append([
                        r["stop_id"],
                        r["stop_name"],
                        lat,
                        lon,
                        sorted(stop_r_idx.get(r["stop_id"], ())),
                    ])
                import gzip
                payload_bytes = json.dumps({"r": r_list, "s": s_list}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                gz_cand = gzip.compress(payload_bytes, compresslevel=6)
                gz_bytes = gz_cand if len(gz_cand) < len(payload_bytes) else None
                etag = '"' + hashlib.md5(payload_bytes).hexdigest() + '"'
                _STOPS_GEO_CACHE["payload_bytes"] = payload_bytes
                _STOPS_GEO_CACHE["gz_bytes"] = gz_bytes
                _STOPS_GEO_CACHE["etag"] = etag

    if etag and request.headers.get("If-None-Match") == etag:
        resp_304 = app.response_class(status=304)
        resp_304.headers["ETag"] = etag
        resp_304.headers["Cache-Control"] = "public, max-age=300"
        return resp_304

    gz_bytes = _STOPS_GEO_CACHE.get("gz_bytes")
    if gz_bytes is not None and "gzip" in request.headers.get("Accept-Encoding", "").lower():
        resp = app.response_class(gz_bytes, status=200, mimetype="application/json")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    else:
        resp = app.response_class(payload_bytes, status=200, mimetype="application/json")
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "public, max-age=300"
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp

@app.route("/api/trip/<path:trip_id>")
def api_trip_timeline(trip_id):
    rows = query_db("""
        SELECT s.trip_id,
               s.stop_sequence,
               s.stop_id,
               COALESCE(si.stop_name, 'Arrêt ' || REPLACE(s.stop_id, 'stop_point:', '')) AS stop_name,
               s.arrival_time,
               COALESCE(s.delay, 0) AS delay,
               si.parent_station
        FROM stops s
        LEFT JOIN stops_info si ON s.stop_id = si.stop_id
        WHERE s.trip_id = ?
        ORDER BY s.stop_sequence ASC
    """, (trip_id,))
    if not rows:
        lt = time.localtime()
        day_key = f"{lt.tm_year}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"
        rows = query_db("""
            SELECT m.trip_id,
                   m.stop_sequence,
                   m.stop_id,
                   COALESCE(m.stop_name, si.stop_name, 'Arrêt ' || REPLACE(m.stop_id, 'stop_point:', '')) AS stop_name,
                   m.arrival_time,
                   0 AS delay,
                   si.parent_station
            FROM metro_schedule m
            LEFT JOIN stops_info si ON m.stop_id = si.stop_id
            WHERE m.trip_id = ? AND m.day_key = ?
            ORDER BY m.stop_sequence ASC
        """, (trip_id, day_key))
    out = [dict(r) for r in rows]
    resp = jsonify(out)
    resp.headers["X-Data-Updated-At"] = str(int(time.time()))
    return resp

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=FLASK_DEBUG)
