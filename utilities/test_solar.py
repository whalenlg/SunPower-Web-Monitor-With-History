#!/usr/bin/env python3
# test_solar.py — Regression tests for the Solar Dashboard
# Creates a fresh test database, seeds it with synthetic data,
# runs all API and connectivity checks, then reports results.
# Usage: python3 utilities/test_solar.py

import requests
import sqlite3
import subprocess
import sys
import os
import json
import time
import csv
import shutil
from datetime import datetime, timedelta

BASE_URL   = "http://localhost:5550"
REPO_ROOT  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_DIR   = os.path.join(REPO_ROOT, "test")
TEST_DB    = os.path.join(TEST_DIR, "test_solar.db")
TEST_PGE   = os.path.join(TEST_DIR, "test_pge.csv")
PASS_MARK  = "✅"
FAIL_MARK  = "❌"

results = []

def test(name, fn):
    try:
        ok, detail = fn()
        status = PASS_MARK if ok else FAIL_MARK
        results.append((ok, name, detail))
        print(f"  {status}  {name}: {detail}")
        return ok
    except Exception as e:
        results.append((False, name, str(e)))
        print(f"  {FAIL_MARK}  {name}: EXCEPTION — {e}")
        return False

def section(title):
    print(f"\n{title}")


# ═══════════════════════════════════════════════════════════════
# SEED — build test database and CSV from scratch
# ═══════════════════════════════════════════════════════════════

def seed_test_db():
    """
    Create a fresh test DB with:
    - 15 panels, 30 days of 2-minute snapshots
    - Panel 2 underperforming (produces 15% of fleet avg) — should trigger alert
    - Panel 1 and 10 are the new inverters (different serial prefix)
    - PGE usage with import and export data
    - One pre-existing alert (dismissed) and one active
    """
    os.makedirs(TEST_DIR, exist_ok=True)
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)

    conn = sqlite3.connect(TEST_DB)

    # Tables
    conn.executescript("""
        CREATE TABLE snapshots (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              INTEGER NOT NULL,
            production_kw   REAL    NOT NULL,
            lifetime_kwh    REAL    NOT NULL,
            accumulated_kwh REAL    NOT NULL,
            panel_count     INTEGER NOT NULL,
            panel_json      TEXT    NOT NULL
        );
        CREATE INDEX idx_ts ON snapshots(ts);

        CREATE TABLE pge_usage (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            hour       INTEGER NOT NULL,
            usage_kwh  REAL NOT NULL DEFAULT 0,
            import_kwh REAL NOT NULL DEFAULT 0,
            export_kwh REAL NOT NULL DEFAULT 0,
            cost_usd   REAL,
            UNIQUE(date, hour)
        );
        CREATE INDEX idx_pge_date ON pge_usage(date);

        CREATE TABLE alerts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ts              INTEGER NOT NULL,
            date            TEXT NOT NULL,
            panel_num       INTEGER NOT NULL,
            serial          TEXT NOT NULL,
            avg_kw          REAL NOT NULL,
            fleet_avg_kw    REAL NOT NULL,
            pct_of_avg      REAL NOT NULL,
            dismissed       INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_alert_date ON alerts(date);
    """)

    SERIALS = [
        ("414051706005940", 1),   # Panel 1  — new inverter
        ("450051739005667", 2),   # Panel 2  — underperformer
        ("450051739005910", 3),
        ("450051739006248", 4),
        ("450051739006249", 5),
        ("450051739006250", 6),
        ("450051739006270", 7),
        ("450051739006273", 8),
        ("450051739006370", 9),
        ("414051706005202", 10),  # Panel 10 — new inverter
        ("450051739006553", 11),
        ("450051739006772", 12),
        ("450051740000048", 13),
        ("450051740000149", 14),
        ("450051740000530", 15),
    ]

    now = int(time.time())
    start_ts = now - (30 * 86400)   # 30 days ago
    accumulated = 0.0
    last_prod   = 0.0
    last_ts     = None
    snapshot_ts = start_ts

    while snapshot_ts <= now:
        dt       = datetime.fromtimestamp(snapshot_ts)
        hour     = dt.hour
        # Solar production curve: 0 at night, peak ~3.5kW midday
        if 6 <= hour <= 19:
            progress  = (hour - 6) / 13.0
            fleet_kw  = 3.5 * 4 * progress * (1 - progress)   # bell curve
        else:
            fleet_kw  = 0.0

        # Build panel list — Panel 2 produces only 15% of its share
        panels = []
        for serial, num in SERIALS:
            if fleet_kw > 0:
                share = fleet_kw / 15
                if num == 2:
                    kw = round(share * 0.15, 4)   # underperforming
                else:
                    kw = round(share * (0.95 + 0.10 * ((num * 7) % 5) / 4), 4)
            else:
                kw = 0.0
            panels.append({
                "panel": num, "serial": serial, "kw": kw,
                "vac": 243.5 if kw > 0 else 0.0,
                "vdc": 52.0  if kw > 0 else 0.0,
                "adc": round(kw / 52.0 * 1000, 3),
                "temp_c": round(35 + kw * 10, 1),
                "state": "working" if kw >= 0 else "error",
            })

        production_kw = sum(p["kw"] for p in panels)

        # Accumulate energy
        if last_ts is not None:
            elapsed = (snapshot_ts - last_ts) / 3600.0
            if elapsed < (10 / 60):
                accumulated += ((last_prod + production_kw) / 2) * elapsed

        last_prod = production_kw
        last_ts   = snapshot_ts

        conn.execute(
            "INSERT INTO snapshots (ts, production_kw, lifetime_kwh, accumulated_kwh, panel_count, panel_json) VALUES (?,?,?,?,?,?)",
            (snapshot_ts, round(production_kw, 4), 0.31, round(accumulated, 4), 15, json.dumps(panels))
        )
        snapshot_ts += 120   # 2 minute intervals

    # PGE data — 30 days hourly
    pge_rows = []
    for day_offset in range(30):
        dt = datetime.now() - timedelta(days=30 - day_offset)
        date_str = dt.strftime("%Y-%m-%d")
        for hour in range(24):
            if 6 <= hour <= 19:
                progress   = (hour - 6) / 13.0
                solar_kwh  = 3.5 * 4 * progress * (1 - progress)
                home_use   = 1.2 + 0.3 * progress
                export_kwh = max(0, round(solar_kwh - home_use, 3))
                import_kwh = max(0, round(home_use - solar_kwh, 3))
            else:
                import_kwh = round(0.4 + 0.1 * (hour % 3), 3)
                export_kwh = 0.0
            cost = round(import_kwh * 0.31 - export_kwh * 0.10, 3)
            pge_rows.append((date_str, hour, import_kwh - export_kwh, import_kwh, export_kwh, cost))

    conn.executemany(
        "INSERT OR REPLACE INTO pge_usage (date, hour, usage_kwh, import_kwh, export_kwh, cost_usd) VALUES (?,?,?,?,?,?)",
        pge_rows
    )

    # Alerts — one dismissed, one active (Panel 2 underperforming)
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT INTO alerts (ts, date, panel_num, serial, avg_kw, fleet_avg_kw, pct_of_avg, dismissed) VALUES (?,?,?,?,?,?,?,?)",
        (int(time.time()) - 86400, yesterday, 2, "450051739005667", 0.014, 0.210, 6.7, 0)
    )
    conn.execute(
        "INSERT INTO alerts (ts, date, panel_num, serial, avg_kw, fleet_avg_kw, pct_of_avg, dismissed) VALUES (?,?,?,?,?,?,?,?)",
        (int(time.time()) - 172800, (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d"),
         2, "450051739005667", 0.018, 0.215, 8.4, 1)  # dismissed
    )

    conn.commit()
    snap_count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    pge_count  = conn.execute("SELECT COUNT(*) FROM pge_usage").fetchone()[0]
    conn.close()
    return snap_count, pge_count


def seed_test_pge_csv():
    """Generate a realistic PG&E Green Button CSV for import testing."""
    rows = []
    base = datetime.now() - timedelta(days=7)
    for day in range(7):
        dt = base + timedelta(days=day)
        date_str = dt.strftime("%Y-%m-%d")
        for hour in range(24):
            if 6 <= hour <= 19:
                p = (hour - 6) / 13.0
                imp = round(max(0, 0.5 - 1.5 * p * (1 - p)), 2)
                exp = round(max(0, 1.5 * p * (1 - p) - 0.5), 2)
            else:
                imp = round(0.4 + 0.1 * (hour % 3), 2)
                exp = 0.0
            cost = round(imp * 0.31 - exp * 0.10, 2)
            rows.append({
                "TYPE": "Electric usage",
                "DATE": date_str,
                "START TIME": f"{hour:02d}:00",
                "END TIME": f"{hour:02d}:59",
                "IMPORT (kWh)": str(imp),
                "EXPORT (kWh)": str(exp),
                "COST": f"${cost:.2f}",
                "NOTES": "",
            })

    with open(TEST_PGE, "w", newline="") as f:
        # Header metadata
        f.write("\n")
        f.write("Name,TEST USER\n")
        f.write("Address,\"123 Test St, Los Gatos CA 95032\"\n")
        f.write("Account Number,1234567890\n")
        f.write("Service,Service 2\n")
        f.write("\n")
        writer = csv.DictWriter(f, fieldnames=["TYPE","DATE","START TIME","END TIME","IMPORT (kWh)","EXPORT (kWh)","COST","NOTES"])
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ═══════════════════════════════════════════════════════════════
# TESTS
# ═══════════════════════════════════════════════════════════════

import atexit

def _emergency_restore():
    """Called on exit/crash — ensures .solar_config is always restored."""
    for p in [
        os.path.join(REPO_ROOT, ".solar_config.test_backup"),
        os.path.join(REPO_ROOT, "html", ".solar_config.test_backup"),
    ]:
        if os.path.exists(p):
            target = p.replace(".test_backup", "")
            shutil.copy2(p, target)
            os.remove(p)
            print(f"\n⚠️  Emergency restore: .solar_config restored from backup")
            break

atexit.register(_emergency_restore)

print("\n🔆 Solar Dashboard Regression Tests")
print(f"   {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print("=" * 60)


# ── 0. Seed test data ─────────────────────────────────────────
section("🌱 Test Data Setup")

snap_count = pge_count = csv_count = 0

def seed_db():
    global snap_count, pge_count
    snap_count, pge_count = seed_test_db()
    return True, f"Created {snap_count:,} snapshots, {pge_count:,} PGE records in {TEST_DB}"

def seed_csv():
    global csv_count
    csv_count = seed_test_pge_csv()
    return True, f"Created {csv_count} rows in {TEST_PGE}"

test("Seed test database", seed_db)
test("Seed test PGE CSV", seed_csv)


# ── 1. Proxy service ──────────────────────────────────────────
section("📡 Proxy Service")

def check_proxy_process():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    procs = [l for l in r.stdout.splitlines() if "proxy.py" in l and "grep" not in l]
    if len(procs) == 0:
        return False, "proxy.py NOT running"
    if len(procs) > 1:
        return False, f"WARNING: {len(procs)} proxy instances (should be 1)"
    return True, "proxy.py running (1 instance)"

def check_proxy_root():
    r = requests.get(f"{BASE_URL}/", timeout=5)
    ok = r.status_code == 200 and "Solar proxy" in r.text
    return ok, f"HTTP {r.status_code} — {r.text[:50].strip()}"

def check_proxy_dashboard():
    r = requests.get(f"{BASE_URL}/solar_dashboard.html", timeout=5)
    ok = r.status_code == 200 and "PVS Solar" in r.text
    return ok, f"HTTP {r.status_code} — dashboard {'found' if ok else 'NOT found'}"

def check_proxy_from_github():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    for l in r.stdout.splitlines():
        if "proxy.py" in l and "grep" not in l:
            ok = "solar_github" in l
            return ok, "Running from solar_github ✓" if ok else f"Running from wrong location: {l.split()[-1]}"
    return False, "proxy.py not found"

test("Proxy running (single instance)", check_proxy_process)
test("Proxy root endpoint", check_proxy_root)
test("Dashboard HTML served", check_proxy_dashboard)
test("Proxy running from solar_github", check_proxy_from_github)


# ── 2. Settings & .solar_config ──────────────────────────────
section("⚙️  Settings")

settings = {}

def check_settings_endpoint():
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    ok = r.status_code == 200
    if ok:
        global settings
        settings = r.json()
    return ok, f"HTTP {r.status_code}" + (f" — db: {settings.get('db_path','?')}" if ok else "")

def check_solar_config():
    for path in [
        os.path.join(REPO_ROOT, ".solar_config"),
        os.path.join(REPO_ROOT, "html", ".solar_config"),
    ]:
        if os.path.exists(path):
            with open(path) as f:
                content = f.read()
            return True, f"Found at {os.path.relpath(path, REPO_ROOT)}"
    return False, ".solar_config not found in solar_github/"

def check_settings_not_hardcoded():
    collector = os.path.join(REPO_ROOT, "collector", "solar_collector.py")
    if not os.path.exists(collector):
        return False, "solar_collector.py not found"
    with open(collector) as f:
        src = f.read()
    bad = 'ALERT_PHONE      = "+1' in src or 'ALERT_PHONE = "+1' in src
    return not bad, "Settings read from .solar_config ✓" if not bad else "ALERT_PHONE still hardcoded!"

def check_db_path():
    db = settings.get("db_path", "")
    ok = bool(db) and os.path.exists(db)
    return ok, f"{db} — {'EXISTS' if ok else 'NOT FOUND'}"

def check_pvs_ip():
    ip = settings.get("pvs_ip", "")
    ok = bool(ip)
    return ok, f"PVS IP: {ip or 'NOT SET'}"

def check_phone():
    phone = settings.get("phone", "")
    ok = bool(phone) and phone != "+14085551234"
    return ok, f"{phone or 'NOT SET'}" + (" ⚠ still placeholder!" if phone == "+14085551234" else "")

def check_no_stale_collector_db():
    stale = os.path.join(REPO_ROOT, "collector", "solar_history.db")
    main  = settings.get("db_path", "")
    if not os.path.exists(stale):
        return True, "No stale collector/solar_history.db"
    stale_size = os.path.getsize(stale)
    main_size  = os.path.getsize(main) if main and os.path.exists(main) else 0
    ok = stale_size <= main_size
    return ok, f"Stale DB: {stale_size//1024}KB, main: {main_size//1024}KB — {'OK (smaller)' if ok else 'WARNING: collector writing to wrong DB!'}"

test("Settings endpoint", check_settings_endpoint)
test(".solar_config exists", check_solar_config)
test("Settings not hardcoded in Python", check_settings_not_hardcoded)
test("Database path configured", check_db_path)
test("PVS IP configured", check_pvs_ip)
test("Alert phone configured", check_phone)
test("No stale collector database", check_no_stale_collector_db)


# ── 3. Test DB — API checks using test database ───────────────
section("🧪 Test Database API Checks")

# Temporarily point proxy at test DB by directly swapping .solar_config
# This avoids writing through the settings API which could leave config corrupted
original_db = settings.get("db_path", "")

# Find .solar_config path
_cfg_candidates = [
    os.path.join(REPO_ROOT, ".solar_config"),
    os.path.join(REPO_ROOT, "html", ".solar_config"),
]
SOLAR_CONFIG_PATH = next((p for p in _cfg_candidates if os.path.exists(p)), _cfg_candidates[0])
SOLAR_CONFIG_BACKUP = SOLAR_CONFIG_PATH + ".test_backup"

def switch_to_test_db():
    # Backup original .solar_config
    if os.path.exists(SOLAR_CONFIG_PATH):
        shutil.copy2(SOLAR_CONFIG_PATH, SOLAR_CONFIG_BACKUP)

    # Read existing config keys
    cfg = {}
    if os.path.exists(SOLAR_CONFIG_PATH):
        for line in open(SOLAR_CONFIG_PATH):
            line = line.strip()
            if line and '=' in line and not line.startswith('#'):
                k, v = line.split('=', 1)
                cfg[k.strip()] = v.strip()

    # Write test DB path only — all other keys preserved
    cfg['SOLAR_DB_PATH'] = TEST_DB
    with open(SOLAR_CONFIG_PATH, 'w') as f:
        for k, v in cfg.items():
            f.write(f"{k}={v}\n")

    # Verify proxy picked it up — proxy reads .solar_config dynamically on every request
    # No restart needed, but give filesystem a moment
    time.sleep(0.5)
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    active = r.json().get("db_path", "")
    ok = active == TEST_DB
    if not ok:
        return False, f"Proxy did not pick up new DB path. Expected: {TEST_DB}, Got: {active}. Check get_db_path() in proxy.py reads dynamically."
    # Double-check by calling an actual data endpoint and confirming it uses test data
    r2 = requests.get(f"{BASE_URL}/accumulated", timeout=5)
    acc = r2.json().get("accumulated_kwh", -1) if r2.status_code == 200 else -1
    return True, f"Switched to test DB ✓ (accumulated={acc:.2f} kWh from test data)"

test("Switch proxy to test database (config backup)", switch_to_test_db)

def check_settings_round_trip():
    """
    Verify that POST /settings writes to .solar_config AND
    GET /settings reads back the same value — proving the full
    GUI save→read cycle works without touching Python files.
    """
    # Read current phone
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    original_phone = r.json().get("phone", "")

    # Write a test value via POST (same path GUI uses)
    test_phone = "+19995550000"
    r = requests.post(f"{BASE_URL}/settings",
                      json={"phone": test_phone},
                      headers={"Content-Type": "application/json"},
                      timeout=5)
    if r.status_code != 200:
        return False, f"POST /settings failed: HTTP {r.status_code}"

    # Verify .solar_config was actually written (not a Python file)
    cfg_val = None
    for p in [SOLAR_CONFIG_PATH]:
        if os.path.exists(p):
            for line in open(p):
                if line.startswith("ALERT_PHONE="):
                    cfg_val = line.strip().split("=",1)[1]
    if cfg_val != test_phone:
        return False, f".solar_config has wrong value: {cfg_val!r} (expected {test_phone!r})"

    # Verify GET /settings reads it back
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    read_back = r.json().get("phone", "")
    if read_back != test_phone:
        return False, f"GET /settings returned {read_back!r} not {test_phone!r}"

    # Restore original phone
    requests.post(f"{BASE_URL}/settings",
                  json={"phone": original_phone},
                  headers={"Content-Type": "application/json"},
                  timeout=5)

    return True, f"POST→.solar_config→GET round-trip ✓ (wrote {test_phone}, read back correctly)"

test("Settings POST→file→GET round-trip", check_settings_round_trip)

def check_dashboard_auto_redirect():
    """
    Test that /solar_dashboard.html without params redirects to the URL
    with ip/user/pass filled in from .solar_config.
    """
    # Request without following redirects
    r = requests.get(f"{BASE_URL}/solar_dashboard.html", allow_redirects=False, timeout=5)
    if r.status_code in (301, 302, 303, 307, 308):
        location = r.headers.get('Location', '')
        has_ip   = 'ip=' in location
        has_user = 'user=' in location
        has_pass = 'pass=' in location
        ok = has_ip and has_user and has_pass
        return ok, f"Redirects to: {location[:80]} {'✓' if ok else '✗ missing params'}"
    elif r.status_code == 200:
        # If no redirect, check that dashboard JS fetches params from /settings
        ok = "fetch('/settings')" in r.text or 'fetch("/settings")' in r.text
        return ok, "No redirect but JS fetches params from /settings ✓" if ok else "No redirect and no param fetch in JS ✗"
    return False, f"Unexpected HTTP {r.status_code}"

def check_dashboard_with_params_no_redirect():
    """
    Test that /solar_dashboard.html WITH params does NOT redirect
    (avoids redirect loop).
    """
    r = requests.get(
        f"{BASE_URL}/solar_dashboard.html",
        params={"ip": "192.168.1.44", "user": "ssm_owner", "pass": "YOUR_PVS_PASSWORD"},
        allow_redirects=False,
        timeout=5
    )
    ok = r.status_code == 200
    return ok, f"HTTP {r.status_code} — {'serves HTML directly ✓' if ok else 'unexpected redirect ✗'}"

def check_settings_has_pvs_params():
    """
    Test that GET /settings returns pvs_ip, pvs_user, pvs_pass
    so the dashboard JS can populate the URL.
    """
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    d = r.json()
    has_ip   = bool(d.get('pvs_ip'))
    has_user = bool(d.get('pvs_user'))
    has_pass = bool(d.get('pvs_pass'))
    ok = has_ip and has_user and has_pass
    return ok, (f"pvs_ip={d.get('pvs_ip')}, pvs_user={d.get('pvs_user')}, "
                f"pvs_pass={'set' if has_pass else 'MISSING'} {'✓' if ok else '✗'}")

test("Dashboard auto-redirect injects ip/user/pass", check_dashboard_auto_redirect)
test("Dashboard with params skips redirect (no loop)", check_dashboard_with_params_no_redirect)
test("Settings API exposes pvs_ip/user/pass for JS", check_settings_has_pvs_params)

def check_settings_invalid_values():
    """
    Test that illegal/edge-case values are handled gracefully.
    The API should either reject them or sanitize them — not crash
    or write corrupt data to .solar_config.
    Saves and restores .solar_config directly to prevent corruption.
    """
    failures = []

    # Backup .solar_config before any invalid writes
    config_backup = None
    if os.path.exists(SOLAR_CONFIG_PATH):
        with open(SOLAR_CONFIG_PATH) as f:
            config_backup = f.read()

    # Read original settings to restore after
    r0 = requests.get(f"{BASE_URL}/settings", timeout=5)
    original = r0.json()

    test_cases = [
        # (description, payload, check_fn)
        ("negative poll_interval",   {"poll_interval": -1},
         lambda r, cfg: r.status_code in (200, 400)),
        ("zero threshold",           {"threshold": 0},
         lambda r, cfg: r.status_code in (200, 400)),
        ("threshold > 100",          {"threshold": 999},
         lambda r, cfg: r.status_code in (200, 400)),
        ("empty phone string",       {"phone": ""},
         lambda r, cfg: r.status_code in (200, 400)),
        ("phone without +",          {"phone": "15555550123"},
         lambda r, cfg: r.status_code in (200, 400)),
        ("alert_check_hour > 23",    {"alert_check_hour": 25},
         lambda r, cfg: r.status_code in (200, 400)),
        ("alert_check_hour < 0",     {"alert_check_hour": -5},
         lambda r, cfg: r.status_code in (200, 400)),
        ("db_path nonexistent",      {"db_path": "/nonexistent/path/db.sqlite"},
         lambda r, cfg: r.status_code in (200, 400)),
        ("SQL injection in pvs_ip",  {"pvs_ip": "'; DROP TABLE snapshots; --"},
         lambda r, cfg: r.status_code in (200, 400)),
        ("XSS in phone",             {"phone": "<script>alert(1)</script>"},
         lambda r, cfg: r.status_code in (200, 400)),
        ("empty POST body",          {},
         lambda r, cfg: r.status_code in (200, 400)),
        ("null value",               {"poll_interval": None},
         lambda r, cfg: r.status_code in (200, 400)),
    ]

    for desc, payload, check in test_cases:
        try:
            r = requests.post(f"{BASE_URL}/settings",
                              json=payload,
                              headers={"Content-Type": "application/json"},
                              timeout=5)
            # Main check: didn't crash with 500
            if r.status_code == 500:
                failures.append(f"{desc}: got 500 (server crash!)")
                continue

            # Verify .solar_config is still valid (parseable key=value pairs)
            if os.path.exists(SOLAR_CONFIG_PATH):
                try:
                    for line in open(SOLAR_CONFIG_PATH):
                        line = line.strip()
                        if line and not line.startswith('#'):
                            if '=' not in line:
                                failures.append(f"{desc}: .solar_config corrupted (no = in line: {line!r})")
                except Exception as e:
                    failures.append(f"{desc}: .solar_config unreadable: {e}")

        except Exception as e:
            failures.append(f"{desc}: exception {e}")

    # Restore .solar_config directly from backup (most reliable)
    if config_backup is not None:
        with open(SOLAR_CONFIG_PATH, 'w') as f:
            f.write(config_backup)
    else:
        # Fallback: restore via API
        requests.post(f"{BASE_URL}/settings",
                      json={k: original.get(k) for k in
                            ["phone","poll_interval","threshold","alert_check_hour","pvs_ip","pvs_pass","db_path"]
                            if original.get(k) is not None},
                      headers={"Content-Type": "application/json"},
                      timeout=5)

    if failures:
        return False, f"{len(failures)} failures: " + "; ".join(failures[:3])
    return True, f"All {len(test_cases)} invalid inputs handled without 500 or config corruption"

def check_pvs_bad_credentials():
    """Test that wrong credentials return a proper error, not a crash."""
    r = requests.get(
        f"{BASE_URL}/devices",
        params={"ip": settings.get("pvs_ip","192.168.1.44"),
                "user": "ssm_owner", "pass": "WRONGPASS"},
        timeout=25
    )
    # Should get 403 or 500 with meaningful message, not a Python traceback
    ok = r.status_code in (200, 403, 500)
    body = r.text[:100]
    no_traceback = "Traceback" not in body
    return ok and no_traceback, f"HTTP {r.status_code} — {'clean error' if no_traceback else 'TRACEBACK EXPOSED!'}"

def check_history_bad_params():
    """Test history API with invalid parameters."""
    failures = []
    cases = [
        ("/history?period=invalid",         [200, 400, 404]),
        ("/history?period=days&since=abc",  [200, 400, 404, 500]),
        ("/history?period=days&since=-1",   [200, 400, 404]),
        ("/history/panels?period=invalid",  [200, 400, 404]),
        ("/weather?period=invalid",         [200, 400, 404, 500]),
    ]
    for url, allowed in cases:
        try:
            r = requests.get(f"{BASE_URL}{url}", timeout=10)
            if r.status_code not in allowed:
                failures.append(f"{url} → {r.status_code}")
            elif r.status_code == 500:
                if "Traceback" in r.text:
                    failures.append(f"{url} → 500 with traceback exposed")
        except Exception as e:
            failures.append(f"{url} → exception: {e}")
    ok = len(failures) == 0
    return ok, f"All {len(cases)} bad params handled cleanly" if ok else f"Issues: {'; '.join(failures)}"


def check_history_with_test_data():
    # Verify we're using test DB
    s = requests.get(f"{BASE_URL}/settings", timeout=5).json()
    if s.get("db_path") != TEST_DB:
        return False, f"Not using test DB! Using: {s.get('db_path')}"
    r = requests.get(f"{BASE_URL}/history?period=days", timeout=10)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code} — db: {s.get('db_path')}"
    d = r.json()
    rows = d.get("aggregated", [])
    has_pge = bool(d.get("pge", []))
    ok = len(rows) >= 25  # should have ~30 days
    return ok, f"{len(rows)} daily rows, PGE overlay: {'yes' if has_pge else 'no'}"

def check_panels_with_test_data():
    s = requests.get(f"{BASE_URL}/settings", timeout=5).json()
    if s.get("db_path") != TEST_DB:
        return False, f"Not using test DB! Using: {s.get('db_path')}"
    r = requests.get(f"{BASE_URL}/history/panels?period=days", timeout=10)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    d = r.json()
    panels = d.get("panels", {})
    count  = len(panels)
    nums   = sorted(int(k) for k in panels.keys())
    ok = count == 15 and max(nums, default=0) <= 15
    return ok, f"{count} panels, numbers 1-{max(nums, default=0)}"

def check_underperforming_panel_in_alerts():
    s = requests.get(f"{BASE_URL}/settings", timeout=5).json()
    if s.get("db_path") != TEST_DB:
        return False, f"Not using test DB! Using: {s.get('db_path')}"
    r = requests.get(f"{BASE_URL}/alerts", timeout=5)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    alerts = r.json().get("alerts", [])
    panel2_alert = [a for a in alerts if a.get("panel_num") == 2]
    ok = len(panel2_alert) > 0
    if ok:
        a = panel2_alert[0]
        return ok, f"Panel 2 alert: {a['pct_of_avg']:.1f}% of fleet avg"
    return ok, f"No Panel 2 alert found ({len(alerts)} total alerts)"

def check_accumulated_with_test_data():
    s = requests.get(f"{BASE_URL}/settings", timeout=5).json()
    if s.get("db_path") != TEST_DB:
        return False, f"Not using test DB! Using: {s.get('db_path')}"
    r = requests.get(f"{BASE_URL}/accumulated", timeout=5)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    kwh = r.json().get("accumulated_kwh", 0)
    ok  = kwh > 10  # 30 days of production should accumulate > 10 kWh
    return ok, f"{kwh:.2f} kWh accumulated ({'OK' if ok else 'suspiciously low'})"

def check_weather_api():
    r = requests.get(f"{BASE_URL}/weather?period=days", timeout=30)
    ok = r.status_code == 200
    if ok:
        rows = len(r.json().get("aggregated", []))
        return ok, f"{rows} weather records"
    return False, f"HTTP {r.status_code}"

test("History API returns 30 days of data", check_history_with_test_data)
test("Panel history returns 15 panels", check_panels_with_test_data)
test("Panel 2 underperformance alert exists", check_underperforming_panel_in_alerts)
test("Accumulated kWh is non-trivial", check_accumulated_with_test_data)
test("Weather API responds", check_weather_api)


# ── 4. PGE CSV import via API ─────────────────────────────────
section("⚡ PGE Import")

def check_pge_import():
    s = requests.get(f"{BASE_URL}/settings", timeout=5).json()
    if s.get("db_path") != TEST_DB:
        return False, f"Not using test DB! Using: {s.get('db_path')}"
    if not os.path.exists(TEST_DB):
        return False, f"Test DB not found at {TEST_DB}"
    with open(TEST_PGE, "rb") as f:
        r = requests.post(
            f"{BASE_URL}/import_pge",
            files={"file": ("test_pge.csv", f, "text/csv")},
            timeout=15
        )
    ok = r.status_code == 200
    if ok:
        d = r.json()
        imported = d.get("imported", 0)
        ok = imported > 100
        return ok, f"Imported {imported} records ({d.get('date_min')} to {d.get('date_max')})"
    return False, f"HTTP {r.status_code} — {r.text[:100]}"

def check_pge_data_in_history():
    r = requests.get(f"{BASE_URL}/history?period=days", timeout=10)
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    pge = r.json().get("pge", [])
    has_import = any(row.get("import_kwh", 0) > 0 for row in pge)
    has_export = any(row.get("export_kwh", 0) > 0 for row in pge)
    ok = len(pge) > 0 and has_import and has_export
    return ok, f"{len(pge)} PGE rows, import: {'✓' if has_import else '✗'}, export: {'✓' if has_export else '✗'}"

test("PGE CSV import via /import_pge", check_pge_import)
test("PGE data visible in history API", check_pge_data_in_history)


# ── 5. Restore production database ───────────────────────────
section("🔄 Restore")

def restore_prod_db():
    if os.path.exists(SOLAR_CONFIG_BACKUP):
        shutil.copy2(SOLAR_CONFIG_BACKUP, SOLAR_CONFIG_PATH)
        os.remove(SOLAR_CONFIG_BACKUP)
        time.sleep(0.5)
        r = requests.get(f"{BASE_URL}/settings", timeout=5)
        active = r.json().get("db_path", "")
        ok = active == original_db
        return ok, f"Restored to {original_db}" if ok else f"Restore failed! proxy using: {active}"
    elif original_db:
        # No backup — write directly
        cfg = {}
        if os.path.exists(SOLAR_CONFIG_PATH):
            for line in open(SOLAR_CONFIG_PATH):
                line = line.strip()
                if line and '=' in line and not line.startswith('#'):
                    k, v = line.split('=', 1)
                    cfg[k.strip()] = v.strip()
        cfg['SOLAR_DB_PATH'] = original_db
        with open(SOLAR_CONFIG_PATH, 'w') as f:
            for k, v in cfg.items():
                f.write(f"{k}={v}\n")
        return True, f"Restored to {original_db} (no backup found)"
    return False, "Cannot restore — no backup and no original path"

test("Restore production database (.solar_config)", restore_prod_db)


# -- 7. Invalid input / boundary tests
section("🚫 Invalid & Boundary Inputs")

test("Invalid settings values handled gracefully", check_settings_invalid_values)
test("PVS bad credentials returns clean error", check_pvs_bad_credentials)
test("History API bad params handled cleanly", check_history_bad_params)


# ── 6. Production DB checks ───────────────────────────────────
section("🗄  Production Database")

prod_db = original_db

def check_prod_snapshots():
    if not prod_db or not os.path.exists(prod_db):
        return False, f"NOT FOUND: {prod_db}"
    conn = sqlite3.connect(prod_db)
    count  = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    latest = conn.execute("SELECT ts FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    conn.close()
    age = int(time.time()) - latest[0] if latest else 999999
    ok  = count > 0 and age < 1800
    return ok, f"{count:,} snapshots, latest {age}s ago"

def check_prod_panel_serials():
    KNOWN = {
        "414051706005940","450051739005667","450051739005910",
        "450051739006248","450051739006249","450051739006250",
        "450051739006270","450051739006273","450051739006370",
        "414051706005202","450051739006553","450051739006772",
        "450051740000048","450051740000149","450051740000530",
    }
    EXCL = {"450051739003329","450051739006552"}
    if not prod_db or not os.path.exists(prod_db):
        return False, "DB not found"
    conn = sqlite3.connect(prod_db)
    row  = conn.execute("SELECT panel_json FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return False, "No snapshots"
    serials = {p["serial"] for p in json.loads(row[0])}
    excl_present = serials & EXCL
    missing      = KNOWN - serials
    ok = not excl_present and not missing
    return ok, f"{len(serials)} panels — {'✓' if ok else f'excluded present: {excl_present}, missing: {missing}'}"

def check_prod_pge():
    if not prod_db or not os.path.exists(prod_db):
        return False, "DB not found"
    conn = sqlite3.connect(prod_db)
    try:
        cols  = [r[1] for r in conn.execute("PRAGMA table_info(pge_usage)").fetchall()]
        count = conn.execute("SELECT COUNT(*) FROM pge_usage").fetchone()[0]
        latest = conn.execute("SELECT MAX(date) FROM pge_usage").fetchone()[0]
        conn.close()
        ok = count > 0 and "import_kwh" in cols and "export_kwh" in cols
        return ok, f"{count:,} PGE records to {latest}, import/export cols: {'✓' if ok else '✗'}"
    except Exception as e:
        conn.close()
        return False, str(e)

test("Production snapshots (recent)", check_prod_snapshots)
test("Production panel serials correct", check_prod_panel_serials)
test("Production PGE data with import/export", check_prod_pge)


# ── 7. Collector service ──────────────────────────────────────
section("📊 Collector Service")

def check_collector_process():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    procs = [l for l in r.stdout.splitlines() if "solar_collector.py" in l and "grep" not in l]
    if not procs:
        return False, "NOT running"
    if len(procs) > 1:
        return False, f"WARNING: {len(procs)} instances (should be 1)"
    return True, "Running (1 instance)"

def check_collector_log():
    for path in [
        os.path.join(REPO_ROOT, "logs", "collector.log"),
        os.path.expanduser("~/solar_dashboard/collector.log"),
    ]:
        if os.path.exists(path):
            with open(path) as f:
                lines = f.readlines()
            saves = [l for l in lines[-30:] if "Saved:" in l]
            db_lines = [l for l in lines if "Database ready:" in l]
            last_db  = db_lines[-1].strip() if db_lines else ""
            using_right_db = "solar_dashboard" in last_db
            ok = len(saves) > 0 and using_right_db
            return ok, f"{len(saves)} recent saves, DB: {'✓' if using_right_db else '✗ ' + last_db[-40:]}"
    return False, "collector.log not found"

test("Collector running (single instance)", check_collector_process)
test("Collector saving data to correct DB", check_collector_log)


# ── 8. PVS connectivity ───────────────────────────────────────
section("🔌 PVS Connection")

pvs_ip   = settings.get("pvs_ip",   "192.168.1.44")
pvs_pass = settings.get("pvs_pass", "")

def check_pvs_devices():
    r = requests.get(
        f"{BASE_URL}/devices",
        params={"ip": pvs_ip, "user": "ssm_owner", "pass": pvs_pass},
        timeout=25
    )
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    devices   = r.json().get("devices", [])
    inverters = [x for x in devices if x.get("TYPE") == "SOLARBRIDGE"]
    meters    = [x for x in devices if "METER" in x.get("TYPE","")]
    excl = {"450051739003329","450051739006552"}
    excl_present = [x["SERIAL"] for x in inverters if x.get("SERIAL") in excl]
    detail = f"{len(inverters)} inverters, {len(meters)} meters"
    if excl_present:
        detail += f" ⚠ excluded serials in PVS: {excl_present}"
    return True, detail

def check_pvs_production():
    r = requests.get(
        f"{BASE_URL}/devices",
        params={"ip": pvs_ip, "user": "ssm_owner", "pass": pvs_pass},
        timeout=25
    )
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    excl = {"450051739003329","450051739006552"}
    inv  = [x for x in r.json().get("devices",[])
            if x.get("TYPE") == "SOLARBRIDGE" and x.get("SERIAL") not in excl]
    kw   = sum(float(x.get("p_3phsum_kw",0)) for x in inv)
    hour = datetime.now().hour
    if 8 <= hour <= 18:
        ok = kw > 0.1
        return ok, f"{kw:.3f} kW {'⚠ expected production' if not ok else '✓'}"
    return True, f"{kw:.3f} kW (nighttime)"

test("PVS device list reachable", check_pvs_devices)
test("PVS production reading", check_pvs_production)


# ── 9. Alert system ───────────────────────────────────────────
section("🔔 Alert System")

def check_alert_config():
    phone  = settings.get("phone", "")
    hour   = settings.get("alert_check_hour", -1)
    thresh = settings.get("threshold", 0)
    sms    = settings.get("sms_enable", False)
    ok = bool(phone) and phone != "+14085551234" and sms
    return ok, f"Phone: {phone}, Hour: {hour}:00, Threshold: {int(thresh*100)}%, SMS: {sms}"

def check_osascript():
    r = subprocess.run(["which", "osascript"], capture_output=True, text=True)
    ok = r.returncode == 0
    return ok, f"osascript: {r.stdout.strip() or 'NOT FOUND'}"

test("Alert configuration complete", check_alert_config)
test("osascript available for SMS", check_osascript)

def check_sms_send():
    """
    Actually sends a test SMS via the same path the alert system uses.
    Cannot auto-verify receipt — user must confirm the message arrived.
    Marked as WARN (not FAIL) since delivery depends on Messages app state.
    """
    phone = settings.get("phone", "")
    if not phone or phone == "+14085551234":
        return False, "No valid phone configured — skipping SMS test"

    r = subprocess.run(["which", "osascript"], capture_output=True, text=True)
    if r.returncode != 0:
        return False, "osascript not available"

    msg = f"[Solar Monitor Test] Regression test SMS sent at {datetime.now().strftime('%H:%M:%S')} — if you see this, SMS alerts are working."

    # Use the same AppleScript logic as send_sms() in solar_collector.py
    sent = False
    for service_type in ["iMessage", "SMS"]:
        script = (
            'tell application "Messages"\n'
            f'    set targetService to 1st service whose service type = {service_type}\n'
            f'    set targetBuddy to buddy "{phone}" of targetService\n'
            f'    send "{msg}" to targetBuddy\n'
            'end tell'
        )
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0:
            sent = True
            break

    if sent:
        # This is a WARN — we can't verify receipt programmatically
        print(f"\n  ⚠️   >>> MANUAL CHECK REQUIRED: Verify SMS arrived at {phone} <<<")
        return True, f"SMS sent to {phone} via {service_type} — CHECK YOUR PHONE to confirm receipt"
    else:
        return False, f"Failed to send SMS (osascript error: {result.stderr[:80]})"

test("SMS alert send (manual verification required)", check_sms_send)


# ═══════════════════════════════════════════════════════════════
# SUMMARY
# ═══════════════════════════════════════════════════════════════
passed = sum(1 for ok, _, _ in results if ok)
failed = sum(1 for ok, _, _ in results if not ok)
total  = len(results)

print("\n" + "=" * 60)
print(f"Results: {passed}/{total} passed", end="")
if failed:
    print(f"  |  {failed} FAILED ❌")
    print("\nFailed tests:")
    for ok, name, detail in results:
        if not ok:
            print(f"  ❌  {name}: {detail}")
else:
    print("  — All good! ✅")
print()

sys.exit(0 if not failed else 1)
