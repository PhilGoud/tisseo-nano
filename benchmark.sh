#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:2015}"
SKIP_DEBUG=0
CONCURRENCY=8
LOAD_ROUNDS=8

for arg in "$@"; do
  case "$arg" in
    --no-debug|--fast) SKIP_DEBUG=1 ;;
    --url=*) BASE_URL="${arg#*=}" ;;
    --concurrency=*) CONCURRENCY="${arg#*=}" ;;
    --rounds=*) LOAD_ROUNDS="${arg#*=}" ;;
    -h|--help)
      echo "Usage: $0 [--url=http://127.0.0.1:2015] [--no-debug|--fast] [--concurrency=8] [--rounds=8]"
      exit 0
      ;;
    http://*|https://*) BASE_URL="$arg" ;;
    *) echo "Option inconnue : $arg" >&2; exit 2 ;;
  esac
done

export BASE_URL SKIP_DEBUG CONCURRENCY LOAD_ROUNDS

python3 - << 'PYEOF'
import concurrent.futures
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ["BASE_URL"].rstrip("/")
SKIP_DEBUG = os.environ.get("SKIP_DEBUG", "0") == "1"
CONCURRENCY = max(1, int(os.environ.get("CONCURRENCY", "8")))
LOAD_ROUNDS = max(1, int(os.environ.get("LOAD_ROUNDS", "8")))

errors_total = 0

def call(path, headers=None, timeout=30):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            dt = (time.perf_counter() - t0) * 1000.0
            return r.status, dt, {k.lower(): v for k, v in r.headers.items()}, body
    except urllib.error.HTTPError as e:
        dt = (time.perf_counter() - t0) * 1000.0
        return e.code, dt, {k.lower(): v for k, v in e.headers.items()}, e.read()
    except Exception as e:
        dt = (time.perf_counter() - t0) * 1000.0
        return 0, dt, {}, str(e).encode("utf-8")

def check_ok(status, allowed=(200,)):
    global errors_total
    if status not in allowed:
        errors_total += 1
        return False
    return True

def percentile(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]

def resolve_stop(query, fallback_id, fallback_name):
    st, _, _, body = call("/api/search?q=" + urllib.parse.quote(query))
    if st == 200:
        try:
            for it in json.loads(body.decode("utf-8")):
                if it.get("kind") != "street" and it.get("stop_id"):
                    return it["stop_id"], it.get("stop_name") or fallback_name
        except Exception:
            pass
    return fallback_id, fallback_name

print(f"Benchmark Tisséo Nano -> {BASE} ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})")

jj_id, jj_name = resolve_stop("Jean Jaurès", "stop_area:SA_1707", "Jean Jaurès")
ar_id, ar_name = resolve_stop("Arènes", "stop_area:SA_364", "Arènes")
mo_id, mo_name = resolve_stop("Morbihan", "stop_area:SA_1556", "Morbihan")
print(f"Arrêts cibles : {jj_name} ({jj_id}) | {ar_name} ({ar_id}) | {mo_name} ({mo_id})\n")

print("=== 1. ASSETS STATIQUES (Gzip + ETag / 304) ===")
for path in ("/", "/style.css", "/script.js", "/manifest.json", "/sw.js"):
    st, dt, hdrs, body = call(path, {"Accept-Encoding": "gzip"})
    check_ok(st, (200,))
    enc = hdrs.get("content-encoding", "-")
    etag = hdrs.get("etag", "-")
    line = f"{path:16} -> {st:3d} | {dt:6.1f} ms | enc={enc:4} | size={len(body):7d} B"
    if etag != "-":
        st2, dt2, _, _ = call(path, {"Accept-Encoding": "gzip", "If-None-Match": etag})
        check_ok(st2, (304,))
        line += f" | 304={st2} ({dt2:4.1f} ms)"
    print(line)

print("\n=== 2. RECHERCHE MÉMOIRE (/api/search, /api/search_stops, /api/search_streets) ===")
for path in (
    "/api/search?q=jean+jaures",
    "/api/search?q=avenue+de+toulouse",
    "/api/search_stops?q=arenes",
    "/api/search_streets?q=alsace",
):
    res_parts = []
    for p in (1, 2):
        st, dt, _, body = call(path)
        check_ok(st, (200,))
        n = len(json.loads(body.decode("utf-8"))) if st == 200 else -1
        res_parts.append(f"p{p}={st} ({dt:5.1f} ms, n={n})")
    print(f"{path:36} -> " + " | ".join(res_parts))

print("\n=== 3. ARRÊTS, LIGNES, HORAIRES & ALERTES ===")
for path in (
    f"/api/stop_routes/{urllib.parse.quote(jj_id)}",
    f"/api/stop_schedules/{urllib.parse.quote(jj_id)}",
    "/api/alerts",
    "/api/crowd_alerts",
):
    st1, dt1, _, _ = call(path, {"Accept-Encoding": "gzip"})
    st2, dt2, _, _ = call(path, {"Accept-Encoding": "gzip"})
    check_ok(st1, (200,))
    check_ok(st2, (200,))
    print(f"{path:42} -> p1={st1} ({dt1:6.1f} ms) | p2={st2} ({dt2:5.1f} ms)")

st1, dt1, hdrs1, body1 = call("/api/stops_geo", {"Accept-Encoding": "gzip"})
check_ok(st1, (200,))
etag_geo = hdrs1.get("etag", "")
enc_geo = hdrs1.get("content-encoding", "-")
st2, dt2, _, _ = call("/api/stops_geo", {"Accept-Encoding": "gzip", "If-None-Match": etag_geo})
check_ok(st2, (304, 200))
print(f"{'/api/stops_geo':42} -> p1={st1} ({dt1:6.1f} ms, enc={enc_geo}, {len(body1)} B) | ETag={st2} ({dt2:5.1f} ms)")

print("\n=== 4. ITINÉRAIRES (/api/route) ===")
now_ts = int(time.time())
today_9h = int(datetime.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp())
route_tests = [
    (f"{jj_name} -> {ar_name} (09:00)", jj_id, ar_id, today_9h, 2),
    (f"{jj_name} -> {mo_name} (09:00)", jj_id, mo_id, today_9h, 3),
    (f"{jj_name} -> {mo_name} (now)",   jj_id, mo_id, now_ts,   1),
]
for label, f_id, t_id, dep_ts, passes in route_tests:
    qs = urllib.parse.urlencode({"from_stop_id": f_id, "to_stop_id": t_id, "depart_ts": dep_ts})
    for p in range(1, passes + 1):
        st, dt, hdrs, body = call(f"/api/route?{qs}")
        check_ok(st, (200,))
        data = json.loads(body.decode("utf-8")) if st == 200 else {}
        routes = data.get("routes") or []
        legs = [" -> ".join(l.get("route_name", "?") for l in (rt.get("legs") or [])) for rt in routes]
        cache_hdr = hdrs.get("x-route-cache", "MISS")
        print(f"[p{p}] {label:32} -> {st} | {dt:6.1f} ms | cache={cache_hdr:4} | routes={len(routes)} | {legs}")

print("\n=== 5. DIAGNOSTIC POSTGRESQL (/api/debug/*) ===")
st_ds, dt_ds, _, body_ds = call("/api/debug/stops?q=jaures")
check_ok(st_ds, (200,))
d_ds = json.loads(body_ds.decode("utf-8")) if st_ds == 200 else {}
print(f"/api/debug/stops -> {st_ds} | {dt_ds:6.1f} ms | ok={d_ds.get('ok')} | n={len(d_ds.get('results') or [])}")

if SKIP_DEBUG:
    print("/api/debug/check -> ignoré (--no-debug)")
else:
    st_dc, dt_dc, _, body_dc = call(f"/api/debug/check?stop_id={urllib.parse.quote(jj_id)}&line=A", timeout=45)
    check_ok(st_dc, (200,))
    d_dc = json.loads(body_dc.decode("utf-8")) if st_dc == 200 else {}
    print(f"/api/debug/check -> {st_dc} | {dt_dc:6.1f} ms | ok={d_dc.get('ok')} | verdict={(d_dc.get('verdict') or {}).get('status')}")

print(f"\n=== 6. CHARGE PARALLÈLE ({5 * LOAD_ROUNDS} requêtes / {CONCURRENCY} threads) ===")
mix = [
    "/api/search?q=purpan",
    f"/api/stop_routes/{urllib.parse.quote(jj_id)}",
    f"/api/stop_schedules/{urllib.parse.quote(jj_id)}",
    "/api/crowd_alerts",
    "/api/stops_geo",
] * LOAD_ROUNDS

t_all = time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as ex:
    results = list(ex.map(lambda u: call(u, {"Accept-Encoding": "gzip"}), mix))
total_ms = (time.perf_counter() - t_all) * 1000.0
load_errs = [r for r in results if r[0] != 200]
errors_total += len(load_errs)
dts = [r[1] for r in results]
rps = (len(results) / (total_ms / 1000.0)) if total_ms > 0 else 0.0
print(
    f"{len(results)} req en {total_ms:.1f} ms ({rps:.1f} req/s) | "
    f"erreurs={len(load_errs)} | min={min(dts):.1f} ms | moy={sum(dts)/len(dts):.1f} ms | "
    f"p95={percentile(dts, 95):.1f} ms | max={max(dts):.1f} ms"
)

print(f"\n=== RÉSUMÉ ===\nErreurs totales : {errors_total}")
sys.exit(1 if errors_total > 0 else 0)
PYEOF
