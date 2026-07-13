#!/usr/bin/env python3
# proxy.py  —  Flask proxy + static server for solar_dashboard.html

from flask import Flask, request, Response, send_from_directory, jsonify
import requests, os, logging, sqlite3, json, time
import urllib3

# DB path — read dynamically from .solar_config so changes take effect without restart
_DEFAULT_DB = os.path.join(os.path.dirname(__file__), "solar_history.db")
# .solar_config lives in repo root (parent of html/)
_CFG_PATH   = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".solar_config")
if not os.path.exists(_CFG_PATH):
    _CFG_PATH = os.path.join(os.path.dirname(__file__), ".solar_config")

def get_db_path():
    if os.path.exists(_CFG_PATH):
        for line in open(_CFG_PATH):
            if line.startswith("SOLAR_DB_PATH="):
                p = line.strip().split("=", 1)[1]
                if p:
                    return p
    return os.environ.get("SOLAR_DB_PATH", _DEFAULT_DB)

# Keep DB_PATH as a property for backwards compat (used in /settings GET)
DB_PATH = get_db_path()

# constants
TIMEOUT_SECS = 20

# Ignore insecure HTTPS warnings for self-signed gateway certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = Flask(__name__, static_folder='.')

# simple in-memory session storage: ip -> requests.Session()
sessions = {}

# Add CORS headers generally (safe for local LAN). Because we serve dashboard from same origin,
# it isn't strictly necessary, but it's harmless and helps debug other clients.
@app.after_request
def add_cors(resp):
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = 'GET,OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization'
    return resp

@app.route('/devices', methods=['GET','OPTIONS'])
def devices():
    if request.method == 'OPTIONS':
        return Response('', status=200)

    ip = request.args.get('ip')
    user = request.args.get('user')
    passwd = request.args.get('pass')

    if not ip:
        return Response("Missing ?ip= parameter", status=400)

    # If username/password provided -> new firmware path (HTTPS login -> cookie -> use cookie)
    if user and passwd:
        sess = sessions.get(ip)
        # login if no session
        if not sess:
            sess = requests.Session()
            try:
                r = sess.get(f"https://{ip}/auth?login", auth=(user, passwd), verify=False, timeout=TIMEOUT_SECS)
            except Exception as e:
                return Response(f"Login error: {e}", status=500)
            if r.status_code != 200 or not sess.cookies:
                # Authentication failed
                return Response(f"Authentication failed (HTTP {r.status_code}).", status=403)
            sessions[ip] = sess

        # fetch device list with stored cookie/session
        try:
            r = sessions[ip].get(f"https://{ip}/cgi-bin/dl_cgi/devices/list", verify=False, timeout=TIMEOUT_SECS)
        except Exception as e:
            return Response(f"Fetch error: {e}", status=500)

        # If the session is invalid (401/403), try re-login once
        if r.status_code in (401, 403):
            try:
                new_sess = requests.Session()
                r2 = new_sess.get(f"https://{ip}/auth?login", auth=(user, passwd), verify=False, timeout=TIMEOUT_SECS)
            except Exception as e:
                return Response(f"Re-login error: {e}", status=500)
            if r2.status_code == 200 and new_sess.cookies:
                sessions[ip] = new_sess
                r = sessions[ip].get(f"https://{ip}/cgi-bin/dl_cgi/devices/list", verify=False, timeout=TIMEOUT_SECS)
            else:
                return Response(f"Authentication failed (HTTP {r2.status_code}).", status=403)

        return Response(r.text, mimetype='application/json', status=r.status_code)

    # No credentials provided -> assume older firmware: try HTTP direct (no auth)
    else:
        try:
            r = requests.get(f"http://{ip}/cgi-bin/dl_cgi/devices/list", timeout=TIMEOUT_SECS)
        except Exception as e:
            return Response(f"Fetch error: {e}", status=500)

        # If server says 401/403 -> it likely requires authentication
        if r.status_code in (401, 403):
            return Response(f"Gateway requires authentication (HTTP {r.status_code}).", status=403)

        return Response(r.text, mimetype='application/json', status=r.status_code)


# ── History API ──────────────────────────────────────────────────────────────

def get_db():
    db_path = get_db_path()
    if not os.path.exists(db_path):
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

@app.route('/history')
def history():
    """
    Returns aggregated history from SQLite.
    Query params:
      period = hours | days | months | years  (default: hours)
      since  = unix timestamp to filter from  (optional)
    """
    period = request.args.get('period', 'hours')
    since  = int(request.args.get('since', 0))
    end    = int(request.args.get('end', 0)) or int(time.time())

    conn = get_db()
    if conn is None:
        return jsonify({"error": "No history database found. Is solar_collector.py running?"}), 404

    rows = conn.execute(
        "SELECT ts, production_kw, lifetime_kwh, accumulated_kwh, panel_count "
        "FROM snapshots WHERE ts >= ? AND ts <= ? ORDER BY ts ASC",
        (since, end)
    ).fetchall()
    conn.close()

    if not rows:
        return jsonify({"snapshots": [], "aggregated": [], "summary": {}})

    # Build bucket key per period
    def bucket_key(ts):
        from datetime import datetime
        d = datetime.fromtimestamp(ts)
        if period == 'hours':
            return d.strftime("%Y-%m-%d %H:00")
        elif period == 'days':
            return d.strftime("%Y-%m-%d")
        elif period == 'months':
            return d.strftime("%Y-%m")
        else:
            return d.strftime("%Y")

    buckets = {}
    for r in rows:
        key = bucket_key(r['ts'])
        if key not in buckets:
            buckets[key] = {'label': key, 'productions': [], 'accumulated_kwhs': [], 'lifetime_kwhs': [], 'count': 0}
        buckets[key]['productions'].append(r['production_kw'])
        buckets[key]['accumulated_kwhs'].append(r['accumulated_kwh'])
        buckets[key]['lifetime_kwhs'].append(r['lifetime_kwh'])
        buckets[key]['count'] += 1

    aggregated = []
    for key in sorted(buckets.keys()):
        b = buckets[key]
        prods = b['productions']
        accs  = b['accumulated_kwhs']
        lts   = b['lifetime_kwhs']
        avg_prod  = sum(prods) / len(prods)
        peak_prod = max(prods)
        energy    = max(accs) - min(accs) if (max(accs) - min(accs)) > 0 else (max(lts) - min(lts))
        aggregated.append({
            'label':          key,
            'avg_production': round(avg_prod, 4),
            'peak_production': round(peak_prod, 4),
            'energy_kwh':     round(energy, 4),
            'count':          b['count'],
        })

    # Summary stats
    latest = rows[-1]
    oldest = rows[0]
    all_prods = [r['production_kw'] for r in rows]
    summary = {
        'lifetime_kwh':    latest['lifetime_kwh'],
        'accumulated_kwh': latest['accumulated_kwh'],
        'peak_kw':         max(all_prods),
        'avg_kw':          round(sum(all_prods) / len(all_prods), 4),
        'total_snapshots': len(rows),
        'first_ts':        oldest['ts'],
        'last_ts':         latest['ts'],
    }

    # Also fetch PGE usage data for the same period
    _pge_conn = get_db()
    pge_rows = _pge_conn.execute(
        "SELECT date, hour, import_kwh, export_kwh, cost_usd FROM pge_usage ORDER BY date, hour"
    ).fetchall() if _pge_conn else []
    if _pge_conn:
        _pge_conn.close()

    def pge_bucket_key(date, hour):
        if period == 'hours':
            return f"{date} {str(hour).zfill(2)}:00"
        elif period == 'days':
            return date
        elif period == 'months':
            return date[:7]
        else:
            return date[:4]

    pge_buckets = {}
    for r in pge_rows:
        key = pge_bucket_key(r['date'], r['hour'])
        if key not in pge_buckets:
            pge_buckets[key] = {'imports': [], 'exports': [], 'costs': []}
        pge_buckets[key]['imports'].append(r['import_kwh'] or 0)
        pge_buckets[key]['exports'].append(r['export_kwh'] or 0)
        if r['cost_usd'] is not None:
            pge_buckets[key]['costs'].append(r['cost_usd'])

    pge_aggregated = []
    for key in sorted(pge_buckets.keys()):
        b = pge_buckets[key]
        pge_aggregated.append({
            'label':      key,
            'import_kwh': round(sum(b['imports']), 4),
            'export_kwh': round(sum(b['exports']), 4),
            'cost_usd':   round(sum(b['costs']), 4) if b['costs'] else None,
        })

    return jsonify({'aggregated': aggregated, 'summary': summary, 'pge': pge_aggregated})


@app.route('/history/panels')
def history_panels():
    """
    Returns per-panel aggregated history from SQLite.
    Query params:
      period = hours | days | months | years  (default: hours)
      since  = unix timestamp to filter from  (optional)
    Response: { panels: { "<panel_num>": { serial, points: [{label, avg_kw, peak_kw}] } } }
    """
    period = request.args.get('period', 'hours')
    since  = int(request.args.get('since', 0))
    end    = int(request.args.get('end', 0)) or int(time.time())

    conn = get_db()
    if conn is None:
        return jsonify({"error": "No history database found. Is solar_collector.py running?"}), 404

    rows = conn.execute(
        "SELECT ts, panel_json FROM snapshots WHERE ts >= ? AND ts <= ? ORDER BY ts ASC",
        (since, end)
    ).fetchall()
    conn.close()

    if not rows:
        return jsonify({"panels": {}, "labels": []})

    from datetime import datetime

    def bucket_key(ts):
        d = datetime.fromtimestamp(ts)
        if period == 'hours':
            return d.strftime("%Y-%m-%d %H:00")
        elif period == 'days':
            return d.strftime("%Y-%m-%d")
        elif period == 'months':
            return d.strftime("%Y-%m")
        else:
            return d.strftime("%Y")

    EXCLUDED_SERIALS = {"450051739003329", "450051739006552"}

    SERIAL_TO_PANEL = {
        "414051706005940": 1,
        "450051739005667": 2,
        "450051739005910": 3,
        "450051739006248": 4,
        "450051739006249": 5,
        "450051739006250": 6,
        "450051739006270": 7,
        "450051739006273": 8,
        "450051739006370": 9,
        "414051706005202": 10,
        "450051739006553": 11,
        "450051739006772": 12,
        "450051740000048": 13,
        "450051740000149": 14,
        "450051740000530": 15,
    }

    # Key by SERIAL — position numbers in DB shift after PVS re-scans
    # Only include serials in our physical panel map
    panel_buckets = {}  # serial -> {label -> [kw values]}
    all_labels = set()

    for r in rows:
        key = bucket_key(r['ts'])
        all_labels.add(key)
        try:
            panels = json.loads(r['panel_json'])
        except Exception:
            continue
        for p in panels:
            serial = p.get('serial', '')
            if not serial or serial in EXCLUDED_SERIALS:
                continue
            if serial not in SERIAL_TO_PANEL:
                continue  # skip unknown/unmapped serials
            panel_buckets.setdefault(serial, {}).setdefault(key, []).append(p.get('kw', 0))

    sorted_labels = sorted(all_labels)

    panels_out = {}
    for serial, buckets in panel_buckets.items():
        physical_num = SERIAL_TO_PANEL[serial]
        points = []
        for label in sorted_labels:
            vals = buckets.get(label)
            if vals:
                points.append({
                    'label': label,
                    'avg_kw': round(sum(vals) / len(vals), 4),
                    'peak_kw': round(max(vals), 4),
                })
            else:
                points.append({'label': label, 'avg_kw': None, 'peak_kw': None})
        panels_out[str(physical_num)] = {
            'serial': serial,
            'points': points,
        }

    return jsonify({'panels': panels_out, 'labels': sorted_labels})


# Los Gatos, CA coordinates
WEATHER_LAT = 37.2358   # Los Gatos, CA
WEATHER_LON = -121.9624

@app.route('/weather')
def weather():
    """
    Fetches hourly temperature from Open-Meteo for Los Gatos, CA.
    Query params:
      period = hours | days | months | years (default: hours)
      start  = YYYY-MM-DD (optional, defaults to 30 days ago)
      end    = YYYY-MM-DD (optional, defaults to today)
    Returns aggregated temperature by period bucket.
    """
    from datetime import datetime, timedelta
    period   = request.args.get('period', 'hours')
    end_dt   = datetime.now()
    # Use since/end params if provided
    since_ts = int(request.args.get('since', 0))
    end_ts   = int(request.args.get('end', 0))
    if since_ts:
        start_dt = datetime.fromtimestamp(since_ts)
    else:
        start_dt = end_dt - timedelta(days=365)
    if end_ts:
        end_dt = datetime.fromtimestamp(end_ts)

    start_str = start_dt.strftime('%Y-%m-%d')
    end_str   = end_dt.strftime('%Y-%m-%d')

    try:
        # Use archive API for historical data, forecast for recent/future
        archive_url = (
            f"https://archive-api.open-meteo.com/v1/archive"
            f"?latitude={WEATHER_LAT}&longitude={WEATHER_LON}"
            f"&start_date={start_str}&end_date={end_str}"
            f"&hourly=temperature_2m&temperature_unit=fahrenheit"
            f"&timezone=America%2FLos_Angeles"
        )
        r = requests.get(archive_url, timeout=20)
        r.raise_for_status()
        data = r.json()

        times  = data['hourly']['time']          # ["2026-06-07T00:00", ...]
        temps  = data['hourly']['temperature_2m'] # [65.2, 64.1, ...]

        def bucket_key(dt_str):
            dt = datetime.fromisoformat(dt_str)
            if period == 'hours':
                return dt.strftime('%Y-%m-%d %H:00')
            elif period == 'days':
                return dt.strftime('%Y-%m-%d')
            elif period == 'months':
                return dt.strftime('%Y-%m')
            else:
                return dt.strftime('%Y')

        buckets = {}
        for t, temp in zip(times, temps):
            if temp is None:
                continue
            key = bucket_key(t)
            buckets.setdefault(key, []).append(temp)

        aggregated = [
            {
                'label':    key,
                'avg_temp': round(sum(vals)/len(vals), 1),
                'max_temp': round(max(vals), 1),
                'min_temp': round(min(vals), 1),
            }
            for key, vals in sorted(buckets.items())
        ]

        return jsonify({'aggregated': aggregated, 'unit': '°F'})

    except Exception as e:
        return jsonify({'error': str(e), 'aggregated': []}), 500


@app.route('/settings', methods=['GET', 'POST'])
def settings():
    """GET: return current collector settings. POST: update them."""
    # collector lives in ../collector/ relative to html/proxy.py
    _base = os.path.dirname(os.path.dirname(__file__))
    collector_path = os.path.join(_base, 'collector', 'solar_collector.py')
    if not os.path.exists(collector_path):
        # fallback: same directory (old layout)
        collector_path = os.path.join(os.path.dirname(__file__), 'solar_collector.py')

    if request.method == 'GET':
        try:
            with open(collector_path) as f:
                src = f.read()
            import re
            def rget(pattern, default=''):
                m = re.search(pattern, src)
                return m.group(1) if m else default
            return jsonify({
                'db_path':          get_db_path(),
                'pvs_ip':           rget(r'PVS_IP\s*=\s*"([^"]*)"'),
                'pvs_user':         rget(r'PVS_USER\s*=\s*"([^"]*)"'),
                'pvs_pass':         rget(r'PVS_PASS\s*=\s*"([^"]*)"'),
                'poll_interval':    int(rget(r'POLL_INTERVAL\s*=\s*(\d+)', '120')),
                'prune_after_days': int(rget(r'PRUNE_AFTER_DAYS\s*=\s*(\d+)', '90')),
                'phone':            rget(r'ALERT_PHONE\s*=\s*"([^"]*)"'),
                'sms_enable':       'ALERT_SMS_ENABLE = True' in src,
                'threshold':        float(rget(r'ALERT_THRESHOLD\s*=\s*([\d.]+)', '0.80')),
                'min_fleet_kw':     float(rget(r'MIN_FLEET_KW_SAMPLE\s*=\s*([\d.]+)', '0.50')),
                'alert_check_hour': int(rget(r'ALERT_CHECK_HOUR\s*=\s*(\d+)', '6')),
                'weather_lat':      WEATHER_LAT,
                'weather_lon':      WEATHER_LON,
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    else:  # POST
        data = request.get_json()
        try:
            with open(collector_path) as f:
                src = f.read()
            import re

            def rsub(pattern, replacement, s):
                return re.sub(pattern, replacement, s)

            if 'db_path' in data:
                # Write DB path to a config file next to proxy.py
                cfg_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.solar_config')
                if not os.path.isdir(os.path.dirname(cfg_path)):
                    cfg_path = os.path.join(os.path.dirname(__file__), '.solar_config')
                with open(cfg_path, 'w') as cf:
                    cf.write(f"SOLAR_DB_PATH={data['db_path']}\n")
            if 'pvs_ip' in data:
                src = rsub(r'PVS_IP\s*=\s*"[^"]*"', f'PVS_IP       = "{data["pvs_ip"]}"', src)
            if 'pvs_pass' in data:
                src = rsub(r'PVS_PASS\s*=\s*"[^"]*"', f'PVS_PASS     = "{data["pvs_pass"]}"', src)
            if 'poll_interval' in data:
                src = rsub(r'POLL_INTERVAL\s*=\s*\d+', f'POLL_INTERVAL    = {int(data["poll_interval"])}', src)
            if 'prune_after_days' in data:
                src = rsub(r'PRUNE_AFTER_DAYS\s*=\s*\d+', f'PRUNE_AFTER_DAYS = {int(data["prune_after_days"])}', src)
            if 'phone' in data:
                src = rsub(r'ALERT_PHONE\s*=\s*"[^"]*"', f'ALERT_PHONE      = "{data["phone"]}"', src)
            if 'threshold' in data:
                src = rsub(r'ALERT_THRESHOLD\s*=\s*[\d.]+', f'ALERT_THRESHOLD  = {float(data["threshold"])/100:.2f}', src)
            if 'sms_enable' in data:
                val = 'True' if data['sms_enable'] else 'False'
                src = rsub(r'ALERT_SMS_ENABLE\s*=\s*(True|False)', f'ALERT_SMS_ENABLE = {val}', src)
            if 'alert_check_hour' in data:
                src = rsub(r'ALERT_CHECK_HOUR\s*=\s*\d+', f'ALERT_CHECK_HOUR = {int(data["alert_check_hour"])}', src)
            if 'min_fleet_kw' in data:
                src = rsub(r'MIN_FLEET_KW_SAMPLE\s*=\s*[\d.]+', f'MIN_FLEET_KW_SAMPLE = {float(data["min_fleet_kw"]):.2f}', src)

            with open(collector_path, 'w') as f:
                f.write(src)

            # Also update proxy weather coords if provided
            proxy_path = os.path.join(os.path.dirname(__file__), 'proxy.py')
            if 'weather_lat' in data or 'weather_lon' in data:
                with open(proxy_path) as f:
                    psrc = f.read()
                if 'weather_lat' in data:
                    psrc = re.sub(r'WEATHER_LAT\s*=\s*[\d.-]+', f'WEATHER_LAT = {float(data["weather_lat"])}', psrc)
                if 'weather_lon' in data:
                    psrc = re.sub(r'WEATHER_LON\s*=\s*[\d.-]+', f'WEATHER_LON = {float(data["weather_lon"])}', psrc)
                with open(proxy_path, 'w') as f:
                    f.write(psrc)

            return jsonify({'ok': True})
        except Exception as e:
            return jsonify({'error': str(e)}), 500


@app.route('/alerts')
def get_alerts():
    """Returns active (undismissed) alerts."""
    conn = get_db()
    if conn is None:
        return jsonify({'alerts': []})
    rows = conn.execute(
        "SELECT id, ts, date, panel_num, serial, avg_kw, fleet_avg_kw, pct_of_avg "
        "FROM alerts WHERE dismissed = 0 ORDER BY ts DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return jsonify({'alerts': [dict(r) for r in rows]})


@app.route('/alerts/dismiss/<int:alert_id>', methods=['POST'])
def dismiss_alert(alert_id):
    """Dismiss a specific alert."""
    conn = get_db()
    if conn is None:
        return jsonify({'error': 'No database'}), 404
    conn.execute("UPDATE alerts SET dismissed = 1 WHERE id = ?", (alert_id,))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})


@app.route('/alerts/dismiss_all', methods=['POST'])
def dismiss_all_alerts():
    """Dismiss all alerts."""
    conn = get_db()
    if conn is None:
        return jsonify({'error': 'No database'}), 404
    conn.execute("UPDATE alerts SET dismissed = 1")
    conn.commit()
    conn.close()
    return jsonify({'ok': True})


@app.route('/import_pge', methods=['POST'])
def import_pge():
    """Accepts a PG&E CSV file upload and imports it into pge_usage table."""
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400

    file = request.files['file']
    if not file.filename.endswith('.csv'):
        return jsonify({'error': 'File must be a .csv'}), 400

    import csv, io
    from datetime import datetime

    conn = get_db()
    if conn is None:
        return jsonify({'error': 'No database found'}), 404

    # Ensure table and columns exist
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pge_usage (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            hour       INTEGER NOT NULL,
            usage_kwh  REAL NOT NULL DEFAULT 0,
            import_kwh REAL NOT NULL DEFAULT 0,
            export_kwh REAL NOT NULL DEFAULT 0,
            cost_usd   REAL,
            UNIQUE(date, hour)
        )
    """)
    for col in ['import_kwh', 'export_kwh']:
        try:
            conn.execute(f"ALTER TABLE pge_usage ADD COLUMN {col} REAL NOT NULL DEFAULT 0")
        except:
            pass
    conn.commit()

    # Read and decode file
    raw = file.read()
    text = None
    for enc in ['utf-8-sig', 'utf-8', 'latin-1']:
        try:
            text = raw.decode(enc)
            break
        except:
            pass
    if not text:
        return jsonify({'error': 'Could not decode file'}), 400

    lines = text.splitlines()

    # Find header row
    data_start = 0
    for i, line in enumerate(lines):
        if 'TYPE' in line and 'DATE' in line and 'START' in line:
            data_start = i
            break

    reader = csv.DictReader(lines[data_start:])
    imported = skipped = 0
    dates = []

    for row in reader:
        try:
            row = {k.strip(): (v.strip() if v else '') for k, v in row.items() if k}
            date_str   = row.get('DATE', '')
            time_str   = row.get('START TIME', '00:00')
            import_kwh = float(row.get('IMPORT (kWh)') or row.get('USAGE (kWh)') or row.get('USAGE') or 0)
            export_kwh = float(row.get('EXPORT (kWh)') or 0)
            cost_str   = (row.get('COST') or '').replace('$', '')
            cost_usd   = float(cost_str) if cost_str else None

            if not date_str:
                continue

            dt = None
            for fmt in ['%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y']:
                try:
                    dt = datetime.strptime(date_str, fmt)
                    break
                except ValueError:
                    continue
            if not dt:
                continue

            hour = int(time_str.split(':')[0])
            usage_kwh = import_kwh - export_kwh
            date_key = dt.strftime('%Y-%m-%d')
            dates.append(date_key)

            conn.execute(
                "INSERT OR REPLACE INTO pge_usage (date, hour, usage_kwh, import_kwh, export_kwh, cost_usd) VALUES (?,?,?,?,?,?)",
                (date_key, hour, usage_kwh, import_kwh, export_kwh, cost_usd)
            )
            imported += 1
        except Exception:
            skipped += 1

    conn.commit()
    conn.close()

    return jsonify({
        'imported': imported,
        'skipped': skipped,
        'date_min': min(dates) if dates else None,
        'date_max': max(dates) if dates else None,
    })


@app.route('/accumulated')
def accumulated():
    """Returns the latest accumulated kWh from the database."""
    conn = get_db()
    if conn is None:
        return jsonify({"accumulated_kwh": 0, "error": "No database"})
    row = conn.execute(
        "SELECT accumulated_kwh, ts FROM snapshots ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({"accumulated_kwh": 0})
    return jsonify({"accumulated_kwh": row["accumulated_kwh"], "ts": row["ts"]})


# Serve the dashboard HTML file from same directory
@app.route('/solar_dashboard.html')
def dashboard():
    return send_from_directory('.', 'solar_dashboard.html')

# simple root help
@app.route('/')
def root():
    return "Solar proxy running. Visit /solar_dashboard.html"

if __name__ == '__main__':
    # production: use systemd; development: run here
    app.run(host='0.0.0.0', port=5550)
