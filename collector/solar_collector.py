#!/usr/bin/env python3
# solar_collector.py — Background data collector for SunPower PVS5
# Polls the PVS every 2 minutes and stores readings in SQLite.
# Runs as a launchd service, independent of the browser dashboard.

import time
import sqlite3
import json
import logging
import os
import sys
import requests
import urllib3
from datetime import datetime

# ── Configuration — all user settings live in .solar_config ───────────────
def _load_config():
    cfg = {}
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in [
        os.path.join(base, ".solar_config"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".solar_config"),
    ]:
        if os.path.exists(path):
            for line in open(path):
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
            break
    return cfg

def _get(key, default, cast=str):
    val = _load_config().get(key, default)
    if val == "":
        val = default
    return cast(val)

PVS_IP           = _get("PVS_IP",           "192.168.1.44")
PVS_USER         = _get("PVS_USER",          "ssm_owner")
PVS_PASS         = _get("PVS_PASS",          "YOUR_PVS_PASSWORD")
POLL_INTERVAL    = _get("POLL_INTERVAL",     120,   int)
TIMEOUT_SECS     = 20
PRUNE_AFTER_DAYS = _get("PRUNE_AFTER_DAYS",  90,    int)
# DB path — read from .solar_config in repo root, fallback to solar_dashboard
def _resolve_db_path():
    _base = os.path.dirname(os.path.dirname(__file__))  # repo root (parent of collector/)
    _cfg  = os.path.join(_base, '.solar_config')
    if os.path.exists(_cfg):
        for line in open(_cfg):
            if line.startswith('SOLAR_DB_PATH='):
                p = line.strip().split('=', 1)[1]
                if p: return p
    return os.path.expanduser('~/solar_dashboard/solar_history.db')

DB_PATH  = _resolve_db_path()
_LOGS    = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")
os.makedirs(_LOGS, exist_ok=True)
LOG_PATH = os.path.join(_LOGS, "collector.log")
# ─────────────────────────────────────────────────────────────────────────────

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger(__name__)


# ── Database setup ────────────────────────────────────────────────────────────

def init_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshots (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              INTEGER NOT NULL,          -- unix timestamp (seconds)
            production_kw   REAL    NOT NULL,
            lifetime_kwh    REAL    NOT NULL,
            accumulated_kwh REAL    NOT NULL,          -- running energy estimate
            panel_count     INTEGER NOT NULL,
            panel_json      TEXT    NOT NULL           -- JSON array of per-panel data
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON snapshots(ts)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          INTEGER NOT NULL,      -- when alert was generated
            date        TEXT NOT NULL,         -- YYYY-MM-DD the alert covers
            panel_num   INTEGER NOT NULL,      -- physical panel number
            serial      TEXT NOT NULL,
            avg_kw      REAL NOT NULL,         -- panel's average kW that day
            fleet_avg_kw REAL NOT NULL,        -- fleet average kW that day
            pct_of_avg  REAL NOT NULL,         -- panel avg / fleet avg * 100
            dismissed   INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_date ON alerts(date)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_checks (
            date TEXT PRIMARY KEY
        )
    """)
    conn.commit()
    log.info(f"Database ready: {DB_PATH}")


# ── Pruning ──────────────────────────────────────────────────────────────────

def prune_old_data(conn):
    """
    For data older than PRUNE_AFTER_DAYS, keep only one sample per hour
    (the one closest to the top of the hour) and delete the rest.
    Runs once per day.
    """
    cutoff = int(time.time()) - (PRUNE_AFTER_DAYS * 86400)

    # Find all rows older than cutoff
    old_rows = conn.execute(
        "SELECT id, ts FROM snapshots WHERE ts < ? ORDER BY ts ASC", (cutoff,)
    ).fetchall()

    if not old_rows:
        return

    # Group by hour bucket, keep the row with ts closest to the hour mark
    buckets = {}
    for row_id, ts in old_rows:
        # Round down to the hour
        hour_bucket = (ts // 3600) * 3600
        if hour_bucket not in buckets:
            buckets[hour_bucket] = []
        buckets[hour_bucket].append((row_id, ts))

    ids_to_delete = []
    for hour_bucket, rows in buckets.items():
        # Keep the sample closest to the top of the hour
        keeper = min(rows, key=lambda r: abs(r[1] - hour_bucket))
        for row_id, ts in rows:
            if row_id != keeper[0]:
                ids_to_delete.append(row_id)

    if ids_to_delete:
        conn.execute(
            f"DELETE FROM snapshots WHERE id IN ({','.join('?' * len(ids_to_delete))})",
            ids_to_delete
        )
        conn.execute("VACUUM")
        conn.commit()
        log.info(f"Pruned {len(ids_to_delete)} old samples (kept 1/hour before {PRUNE_AFTER_DAYS}d ago)")


# ── PVS authentication & fetch ────────────────────────────────────────────────

session = requests.Session()
session_valid = False

def login():
    global session, session_valid
    session = requests.Session()
    try:
        r = session.get(
            f"https://{PVS_IP}/auth?login",
            auth=(PVS_USER, PVS_PASS),
            verify=False,
            timeout=TIMEOUT_SECS
        )
        if r.status_code == 200 and session.cookies:
            session_valid = True
            log.info("PVS login successful")
            return True
        else:
            log.warning(f"PVS login failed: HTTP {r.status_code}")
            session_valid = False
            return False
    except Exception as e:
        log.error(f"PVS login error: {e}")
        session_valid = False
        return False


def fetch_devices():
    global session_valid
    if not session_valid:
        if not login():
            return None

    for attempt in range(2):
        try:
            r = session.get(
                f"https://{PVS_IP}/cgi-bin/dl_cgi/devices/list",
                verify=False,
                timeout=TIMEOUT_SECS
            )
            if r.status_code in (401, 403):
                log.warning("Session expired, re-logging in...")
                session_valid = False
                if not login():
                    return None
                continue  # retry with new session

            if r.status_code != 200:
                log.error(f"Fetch failed: HTTP {r.status_code}")
                return None

            return r.json()

        except Exception as e:
            log.error(f"Fetch error (attempt {attempt+1}): {e}")
            session_valid = False
            if attempt == 0:
                log.info("Retrying with fresh login...")
                if not login():
                    return None
            else:
                return None
    return None


# ── Data extraction ───────────────────────────────────────────────────────────

def extract_data(data):
    devices = data.get("devices", [])

    meter_p    = next((d for d in devices if d.get("TYPE") == "PVS5-METER-P"), None)
    # Exclude decommissioned inverters
    EXCLUDED_SERIALS = {"450051739003329", "450051739006552", "450051739005667"}
    inverters  = [d for d in devices if d.get("TYPE") == "SOLARBRIDGE"
                  and d.get("SERIAL") not in EXCLUDED_SERIALS]

    # Production: use meter if non-zero, else sum inverters
    meter_kw = float(meter_p.get("p_3phsum_kw", 0) or 0) if meter_p else 0
    inv_sum_kw = sum(float(inv.get("p_3phsum_kw", 0) or 0) for inv in inverters)
    production_kw = meter_kw if meter_kw > 0.005 else inv_sum_kw

    # Lifetime from meter (may be stale/zero)
    lifetime_kwh = float(meter_p.get("net_ltea_3phsum_kwh", 0) or 0) if meter_p else 0

    # Per-panel summary
    panels = []
    for i, inv in enumerate(inverters):
        kw   = float(inv.get("p_3phsum_kw",    0) or 0)
        vac  = float(inv.get("vln_3phavg_v",   0) or 0)
        vdc  = float(inv.get("v_mppt1_v",      0) or 0)
        adc  = float(inv.get("i_mppt1_a",      0) or 0)
        temp = float(inv.get("t_htsnk_degc",   0) or 0)
        panels.append({
            "panel": i + 1,
            "serial": inv.get("SERIAL", ""),
            "kw": round(kw, 4),
            "vac": round(vac, 2),
            "vdc": round(vdc, 2),
            "adc": round(adc, 3),
            "temp_c": round(temp, 1),
            "state": inv.get("STATE", ""),
        })

    return production_kw, lifetime_kwh, panels


# ── Panel serial → physical number map ───────────────────────────────────────

SERIAL_TO_PANEL = {
    "414051706005940": 1,
    "450051814001118": 2,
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

# Alert settings read fresh from .solar_config on each collector start
ALERT_CHECK_HOUR    = _get("ALERT_CHECK_HOUR",   6,      int)
ALERT_THRESHOLD     = _get("ALERT_THRESHOLD",    0.80,   float)
MIN_FLEET_KW        = 0.15  # suppress alerts on cloudy days (< 150W fleet avg)
MIN_FLEET_KW_SAMPLE = _get("MIN_FLEET_KW",      0.50,   float)
ALERT_PHONE         = _get("ALERT_PHONE",        "")
ALERT_SMS_ENABLE    = _get("ALERT_SMS_ENABLE",   "True") == "True"

def send_sms(message):
    """Send an iMessage/SMS via macOS Messages app using AppleScript."""
    if not ALERT_SMS_ENABLE or not ALERT_PHONE:
        return
    try:
        import subprocess
        # Build AppleScript — try iMessage first, fall back to SMS
        for service_type in ["iMessage", "SMS"]:
            script = (
                'tell application "Messages"\n'
                '    set targetService to 1st service whose service type = ' + service_type + '\n'
                '    set targetBuddy to buddy "' + ALERT_PHONE + '" of targetService\n'
                '    send "' + message.replace('"', '\\"') + '" to targetBuddy\n'
                'end tell'
            )
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                log.info(f"SMS sent via {service_type} to {ALERT_PHONE}")
                return
        log.error("SMS failed via both iMessage and SMS")
    except Exception as e:
        log.error(f"SMS error: {e}")


def check_panel_alerts(conn, date_str):
    """
    Check yesterday's snapshots for underperforming panels.
    Only runs once per day, skips if already checked this date.
    """
    # Skip if already ran a full check for this date (alerts table has a record OR
    # we store a sentinel row). Use a separate tracking table to avoid re-checking.
    done = conn.execute(
        "SELECT COUNT(*) FROM alert_checks WHERE date = ?", (date_str,)
    ).fetchone()[0]
    if done > 0:
        log.info(f"Alert check: already checked {date_str}")
        return

    # Get all snapshots for the date where fleet was producing
    rows = conn.execute(
        "SELECT panel_json, production_kw FROM snapshots WHERE ts >= ? AND ts < ? AND production_kw > ?",
        (
            int(datetime.strptime(date_str, '%Y-%m-%d').timestamp()),
            int(datetime.strptime(date_str, '%Y-%m-%d').timestamp()) + 86400,
            MIN_FLEET_KW
        )
    ).fetchall()

    if not rows:
        log.info(f"Alert check: no production data for {date_str} — will retry tomorrow")
        # Don't insert a dummy record — let it retry next day naturally
        return

    # Accumulate per-panel kW readings — only during good production periods
    panel_readings = {}  # serial -> [kw values]
    for row in rows:
        try:
            panels = json.loads(row[0] if isinstance(row, tuple) else row['panel_json'])
            # Calculate fleet total for this snapshot
            fleet_kw = sum(p.get('kw', 0) for p in panels
                          if p.get('serial', '') in SERIAL_TO_PANEL)
            if fleet_kw < MIN_FLEET_KW_SAMPLE:
                continue  # skip low-production snapshots (night, heavy cloud)
            for p in panels:
                serial = p.get('serial', '')
                if serial not in SERIAL_TO_PANEL:
                    continue
                panel_readings.setdefault(serial, []).append(p.get('kw', 0))
        except:
            continue

    if not panel_readings:
        return

    # Calculate averages
    panel_avgs = {s: sum(vals)/len(vals) for s, vals in panel_readings.items()}
    fleet_avg  = sum(panel_avgs.values()) / len(panel_avgs)

    if fleet_avg < MIN_FLEET_KW:
        log.info(f"Alert check: fleet avg too low ({fleet_avg:.4f} kW), skipping")
        return

    now_ts = int(time.time())
    alert_count = 0
    for serial, avg_kw in panel_avgs.items():
        pct = (avg_kw / fleet_avg) * 100
        if pct < (ALERT_THRESHOLD * 100):
            panel_num = SERIAL_TO_PANEL[serial]
            conn.execute(
                """INSERT OR IGNORE INTO alerts
                   (ts, date, panel_num, serial, avg_kw, fleet_avg_kw, pct_of_avg)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (now_ts, date_str, panel_num, serial,
                 round(avg_kw, 4), round(fleet_avg, 4), round(pct, 1))
            )
            alert_count += 1
            log.warning(f"ALERT: Panel {panel_num} ({serial}) averaged {avg_kw:.3f} kW "
                       f"= {pct:.1f}% of fleet avg {fleet_avg:.3f} kW on {date_str}")

            # Send SMS — different message if completely dead vs just low
            if avg_kw < 0.001:
                msg = (f"Solar Alert: Panel {panel_num} produced 0W on {date_str} — "
                       f"inverter may have failed. Fleet avg: {round(fleet_avg*1000)}W. "
                       f"Check dashboard for details.")
            else:
                msg = (f"Solar Alert: Panel {panel_num} underperformed on {date_str}. "
                       f"Output: {round(avg_kw*1000)}W ({pct:.0f}% of {round(fleet_avg*1000)}W avg). "
                       f"Check dashboard for details.")
            send_sms(msg)

    conn.commit()
    # Mark this date as fully checked so we don't re-run
    conn.execute("INSERT OR IGNORE INTO alert_checks (date) VALUES (?)", (date_str,))
    conn.commit()
    log.info(f"Alert check complete for {date_str}: {alert_count} alerts generated")


# ── Main loop ────────────────────────────────────────────────────────────────

def run():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    init_db(conn)

    last_ts = None
    accumulated_kwh = 0.0
    last_production_kw = 0.0

    # Resume accumulated_kwh from last DB entry if exists
    row = conn.execute(
        "SELECT ts, accumulated_kwh, production_kw FROM snapshots ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    if row:
        last_ts = row[0]
        accumulated_kwh = row[1]
        last_production_kw = row[2]
        log.info(f"Resuming from last snapshot: {datetime.fromtimestamp(last_ts)}, "
                 f"accumulated={accumulated_kwh:.3f} kWh")

    log.info(f"Collector starting — polling every {POLL_INTERVAL}s")

    last_prune_day  = None  # track which calendar day we last pruned
    last_alert_date = None  # track which date we last ran alert check

    while True:
        try:
            now = int(time.time())
            data = fetch_devices()

            # Always check time-based tasks regardless of PVS connectivity
            today = datetime.fromtimestamp(now).date()
            current_hour = datetime.fromtimestamp(now).hour

            # Prune once per day at midnight
            if last_prune_day != today:
                last_prune_day = today
                prune_old_data(conn)

            # Alert check fires at ALERT_CHECK_HOUR each day (checking yesterday)
            from datetime import timedelta
            yesterday = (today - timedelta(days=1)).strftime('%Y-%m-%d')
            alert_due = current_hour >= ALERT_CHECK_HOUR
            if alert_due and last_alert_date != today:
                last_alert_date = today
                check_panel_alerts(conn, yesterday)

            if data is None:
                log.warning("No data received from PVS, skipping save")
                time.sleep(POLL_INTERVAL)
                continue

            production_kw, lifetime_kwh, panels = extract_data(data)

            # Accumulate energy: trapezoid rule (kW × hours elapsed)
            if last_ts is not None:
                hours_elapsed = (now - last_ts) / 3600.0
                # Cap gap at 10 minutes to avoid accumulating during downtime
                if hours_elapsed < (10 / 60):
                    delta_kwh = ((last_production_kw + production_kw) / 2) * hours_elapsed
                    accumulated_kwh += delta_kwh

            conn.execute(
                """INSERT INTO snapshots
                   (ts, production_kw, lifetime_kwh, accumulated_kwh, panel_count, panel_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (now, round(production_kw, 4), round(lifetime_kwh, 4),
                 round(accumulated_kwh, 4), len(panels), json.dumps(panels))
            )
            conn.commit()

            last_ts = now
            last_production_kw = production_kw

            log.info(
                f"Saved: {production_kw:.3f} kW  |  "
                f"lifetime={lifetime_kwh:.2f} kWh  |  "
                f"accumulated={accumulated_kwh:.3f} kWh  |  "
                f"{len(panels)} panels"
            )

        except Exception as e:
            log.error(f"Unexpected error in poll loop: {e}", exc_info=True)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run()
