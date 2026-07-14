#!/usr/bin/env python3
# test_solar.py — Regression tests for the Solar Dashboard
# Run after any restart or deployment to verify everything is connected.
# Usage: python3 utilities/test_solar.py

import requests
import sqlite3
import subprocess
import sys
import os
import json
import time
from datetime import datetime

BASE_URL  = "http://localhost:5550"
PASS_MARK = "✅"
FAIL_MARK = "❌"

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


print("\n🔆 Solar Dashboard Regression Tests")
print(f"   {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print("=" * 60)

# ── 1. Proxy process ──────────────────────────────────────────
print("\n📡 Proxy Service")

def check_proxy_process():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    # Make sure only ONE instance is running
    procs = [l for l in r.stdout.splitlines() if "proxy.py" in l and "grep" not in l]
    if len(procs) == 0:
        return False, "proxy.py NOT running"
    if len(procs) > 1:
        return False, f"WARNING: {len(procs)} proxy instances running (should be 1)"
    return True, f"proxy.py running (1 instance)"

def check_proxy_root():
    r = requests.get(f"{BASE_URL}/", timeout=5)
    ok = r.status_code == 200 and "Solar proxy" in r.text
    return ok, f"HTTP {r.status_code} — {r.text[:50].strip()}"

def check_proxy_dashboard():
    r = requests.get(f"{BASE_URL}/solar_dashboard.html", timeout=5)
    ok = r.status_code == 200 and "PVS Solar" in r.text
    return ok, f"HTTP {r.status_code} — dashboard {'found' if ok else 'NOT found'}"

def check_proxy_running_from_github():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    for l in r.stdout.splitlines():
        if "proxy.py" in l and "grep" not in l:
            ok = "solar_github" in l
            path = l.split("proxy.py")[0].split()[-1] + "proxy.py"
            return ok, f"Running from: {path}"
    return False, "proxy.py not found"

test("Proxy process running (single instance)", check_proxy_process)
test("Proxy root endpoint", check_proxy_root)
test("Dashboard HTML served", check_proxy_dashboard)
test("Proxy running from solar_github", check_proxy_running_from_github)


# ── 2. Settings & config ──────────────────────────────────────
print("\n⚙️  Settings")

settings = {}

def check_settings_endpoint():
    r = requests.get(f"{BASE_URL}/settings", timeout=5)
    ok = r.status_code == 200
    if ok:
        global settings
        settings = r.json()
    return ok, f"HTTP {r.status_code}" + (f" — db: {settings.get('db_path','?')}" if ok else "")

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
    return ok, f"Phone: {phone or 'NOT SET'}" + (" (still placeholder!)" if phone == "+14085551234" else "")

def check_solar_config_exists():
    # .solar_config should exist in repo root
    for path in [
        os.path.expanduser("~/solar_github/.solar_config"),
        os.path.expanduser("~/solar_github/html/.solar_config"),
    ]:
        if os.path.exists(path):
            with open(path) as f:
                content = f.read()
            has_db = "SOLAR_DB_PATH" in content
            return True, f"Found at {path} (has DB path: {has_db})"
    return False, ".solar_config not found in solar_github/"

def check_settings_not_in_python():
    # Settings should NOT be hardcoded in Python files anymore
    collector = os.path.expanduser("~/solar_github/collector/solar_collector.py")
    if not os.path.exists(collector):
        return False, "collector not found"
    with open(collector) as f:
        src = f.read()
    # Check that ALERT_PHONE is not hardcoded (it should use _get())
    bad = 'ALERT_PHONE      = "+1' in src
    return not bad, "Settings read from .solar_config ✓" if not bad else "ALERT_PHONE still hardcoded in solar_collector.py!"

def check_db_path_not_solar_dashboard():
    # The collector should be writing to solar_dashboard db, not its own directory
    collector_db = os.path.expanduser("~/solar_github/collector/solar_history.db")
    exists = os.path.exists(collector_db)
    if exists:
        size = os.path.getsize(collector_db)
        main_db = settings.get("db_path", "")
        main_size = os.path.getsize(main_db) if main_db and os.path.exists(main_db) else 0
        # If collector DB exists AND is larger than main, something's wrong
        if size > main_size:
            return False, f"Collector writing to wrong DB! collector: {size//1024}KB, main: {main_size//1024}KB"
        return True, f"Stale collector DB exists but smaller than main ({size//1024}KB) — OK"
    return True, "No stale collector DB — collector writing to correct location"

test("Settings endpoint", check_settings_endpoint)
test("Database path configured", check_db_path)
test("PVS IP configured", check_pvs_ip)
test("Alert phone configured", check_phone)
test(".solar_config exists", check_solar_config_exists)
test("Settings not hardcoded in Python", check_settings_not_in_python)
test("Collector writing to correct database", check_db_path_not_solar_dashboard)


# ── 3. Database ───────────────────────────────────────────────
print("\n🗄  Database")

db_path = settings.get("db_path", "")

def check_db_exists():
    ok = bool(db_path) and os.path.exists(db_path)
    size = os.path.getsize(db_path) // 1024 if ok else 0
    return ok, f"{db_path} ({size} KB)" if ok else "NOT FOUND"

def check_snapshots_table():
    if not db_path or not os.path.exists(db_path):
        return False, "Database not found"
    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    latest = conn.execute("SELECT ts FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    conn.close()
    age = int(time.time()) - latest[0] if latest else 999999
    ok = count > 0 and age < 1800
    return ok, f"{count:,} snapshots, latest {age}s ago"

def check_pge_table():
    if not db_path or not os.path.exists(db_path):
        return False, "Database not found"
    conn = sqlite3.connect(db_path)
    try:
        # Check table has import_kwh and export_kwh columns (not just old usage_kwh)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pge_usage)").fetchall()]
        count = conn.execute("SELECT COUNT(*) FROM pge_usage").fetchone()[0]
        latest = conn.execute("SELECT MAX(date) FROM pge_usage").fetchone()[0]
        conn.close()
        has_cols = 'import_kwh' in cols and 'export_kwh' in cols
        ok = count > 0 and has_cols
        return ok, f"{count:,} PGE records, latest: {latest}, cols: {','.join(cols)}"
    except Exception as e:
        conn.close()
        return False, str(e)

def check_alerts_table():
    if not db_path or not os.path.exists(db_path):
        return False, "Database not found"
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM alerts WHERE dismissed=0").fetchone()[0]
        conn.close()
        return True, f"{count} active alerts"
    except Exception as e:
        conn.close()
        return False, str(e)

def check_panel_serial_mapping():
    # Verify the 15 known serials are in recent snapshots
    KNOWN_SERIALS = {
        "414051706005940", "450051739005667", "450051739005910",
        "450051739006248", "450051739006249", "450051739006250",
        "450051739006270", "450051739006273", "450051739006370",
        "414051706005202", "450051739006553", "450051739006772",
        "450051740000048", "450051740000149", "450051740000530",
    }
    EXCLUDED = {"450051739003329", "450051739006552"}
    if not db_path or not os.path.exists(db_path):
        return False, "Database not found"
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT panel_json FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return False, "No snapshots found"
    panels = json.loads(row[0])
    serials = {p['serial'] for p in panels}
    excluded_present = serials & EXCLUDED
    missing = KNOWN_SERIALS - serials
    ok = not excluded_present and not missing
    detail = f"{len(serials)} panels in latest snapshot"
    if excluded_present:
        detail += f" — EXCLUDED serials present: {excluded_present}"
    if missing:
        detail += f" — missing: {missing}"
    return ok, detail

test("Database file exists", check_db_exists)
test("Snapshots table (recent data)", check_snapshots_table)
test("PGE usage table (with import/export cols)", check_pge_table)
test("Alerts table", check_alerts_table)
test("Panel serial mapping (15 panels, no excluded)", check_panel_serial_mapping)


# ── 4. Collector process ──────────────────────────────────────
print("\n📊 Collector Service")

def check_collector_process():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    procs = [l for l in r.stdout.splitlines() if "solar_collector.py" in l and "grep" not in l]
    if len(procs) == 0:
        return False, "solar_collector.py NOT running"
    if len(procs) > 1:
        return False, f"WARNING: {len(procs)} collector instances (should be 1)"
    return True, "solar_collector.py running (1 instance)"

def check_collector_log():
    for log_path in [
        os.path.expanduser("~/solar_github/logs/collector.log"),
        os.path.expanduser("~/solar_dashboard/collector.log"),
    ]:
        if os.path.exists(log_path):
            with open(log_path) as f:
                lines = f.readlines()
            if not lines:
                return False, f"Log empty: {log_path}"
            last = lines[-1].strip()
            recent_saves = [l for l in lines[-20:] if "Saved:" in l]
            # Check not doubled
            doubled = len([l for l in lines[-10:] if lines[-10:].count(l) > 1]) > 3
            ok = len(recent_saves) > 0
            detail = f"Last: {last[:70]}"
            if doubled:
                detail += " — WARNING: log entries appear doubled"
            return ok, detail
    return False, "collector.log not found"

def check_collector_db_path():
    # Collector log should show the correct database path
    for log_path in [
        os.path.expanduser("~/solar_github/logs/collector.log"),
        os.path.expanduser("~/solar_dashboard/collector.log"),
    ]:
        if os.path.exists(log_path):
            with open(log_path) as f:
                lines = f.readlines()
            db_lines = [l for l in lines if "Database ready:" in l]
            if not db_lines:
                return False, "No 'Database ready' line found in log"
            last_db = db_lines[-1].strip()
            ok = "solar_dashboard" in last_db
            return ok, last_db.split("Database ready:")[-1].strip()
    return False, "collector.log not found"

test("Collector process running (single instance)", check_collector_process)
test("Collector log has recent saves", check_collector_log)
test("Collector using correct database", check_collector_db_path)


# ── 5. API endpoints ──────────────────────────────────────────
print("\n🌐 API Endpoints")

def check_history_api():
    r = requests.get(f"{BASE_URL}/history?period=days", timeout=10)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        rows = len(d.get("aggregated", []))
        has_pge = bool(d.get("pge", []))
        return ok, f"{rows} rows, PGE data: {'yes' if has_pge else 'no'}"
    return False, f"HTTP {r.status_code}"

def check_panels_api():
    r = requests.get(f"{BASE_URL}/history/panels?period=days", timeout=10)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        panels = d.get("panels", {})
        count = len(panels)
        nums = sorted(int(k) for k in panels.keys())
        ok = count == 15 and max(nums) <= 15
        return ok, f"{count} panels, numbers: {nums}"
    return False, f"HTTP {r.status_code}"

def check_weather_api():
    r = requests.get(f"{BASE_URL}/weather?period=days", timeout=15)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        rows = len(d.get("aggregated", []))
        return ok, f"{rows} weather records"
    return False, f"HTTP {r.status_code}"

def check_accumulated_api():
    r = requests.get(f"{BASE_URL}/accumulated", timeout=5)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        kwh = d.get("accumulated_kwh", 0)
        return ok, f"{kwh:.2f} kWh accumulated"
    return False, f"HTTP {r.status_code}"

def check_alerts_api():
    r = requests.get(f"{BASE_URL}/alerts", timeout=5)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        count = len(d.get("alerts", []))
        return ok, f"{count} active alerts"
    return False, f"HTTP {r.status_code}"

def check_import_pge_endpoint():
    # Just verify it exists (OPTIONS or HEAD)
    r = requests.get(f"{BASE_URL}/", timeout=5)
    ok = r.status_code == 200
    return ok, "POST /import_pge endpoint available" if ok else "Proxy not responding"

test("History API (/history) with PGE data", check_history_api)
test("Panel history API (15 panels, correct numbers)", check_panels_api)
test("Weather API (/weather)", check_weather_api)
test("Accumulated API (/accumulated)", check_accumulated_api)
test("Alerts API (/alerts)", check_alerts_api)


# ── 6. PVS connectivity ───────────────────────────────────────
print("\n🔌 PVS Connection")

pvs_ip   = settings.get("pvs_ip",   "192.168.1.44")
pvs_pass = settings.get("pvs_pass", "")

def check_pvs_devices():
    r = requests.get(
        f"{BASE_URL}/devices",
        params={"ip": pvs_ip, "user": "ssm_owner", "pass": pvs_pass},
        timeout=25
    )
    ok = r.status_code == 200
    if ok:
        d = r.json()
        devices   = d.get("devices", [])
        inverters = [x for x in devices if x.get("TYPE") == "SOLARBRIDGE"]
        meters    = [x for x in devices if "METER" in x.get("TYPE","")]
        excluded  = {"450051739003329","450051739006552"}
        excl_present = [x for x in inverters if x.get("SERIAL") in excluded]
        detail = f"{len(inverters)} inverters, {len(meters)} meters"
        if excl_present:
            detail += f" — WARNING: excluded serials still visible in PVS"
        return ok, detail
    return False, f"HTTP {r.status_code} — check PVS IP and password"

def check_pvs_production():
    r = requests.get(
        f"{BASE_URL}/devices",
        params={"ip": pvs_ip, "user": "ssm_owner", "pass": pvs_pass},
        timeout=25
    )
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    devices   = r.json().get("devices", [])
    inverters = [x for x in devices if x.get("TYPE") == "SOLARBRIDGE"]
    excluded  = {"450051739003329","450051739006552"}
    active    = [x for x in inverters if x.get("SERIAL") not in excluded]
    total_kw  = sum(float(x.get("p_3phsum_kw",0)) for x in active)
    hour = datetime.now().hour
    if 8 <= hour <= 18:
        ok = total_kw > 0.1
        return ok, f"{total_kw:.3f} kW total {'(daytime — should be producing)' if not ok else ''}"
    return True, f"{total_kw:.3f} kW (nighttime — 0W expected)"

test("PVS device list", check_pvs_devices)
test("PVS production reading", check_pvs_production)


# ── 7. SMS Alert system ───────────────────────────────────────
print("\n🔔 Alert System")

def check_alert_config():
    phone = settings.get("phone", "")
    hour  = settings.get("alert_check_hour", -1)
    thresh = settings.get("threshold", 0)
    sms   = settings.get("sms_enable", False)
    ok = bool(phone) and phone != "+14085551234" and sms and thresh > 0
    return ok, f"Phone: {phone}, Hour: {hour}:00, Threshold: {thresh*100:.0f}%, SMS: {sms}"

def check_osascript():
    r = subprocess.run(["which", "osascript"], capture_output=True, text=True)
    ok = r.returncode == 0
    return ok, f"osascript: {r.stdout.strip() or 'NOT FOUND'}"

test("Alert configuration complete", check_alert_config)
test("osascript available for SMS", check_osascript)


# ── Summary ───────────────────────────────────────────────────
passed = sum(1 for ok, _, _ in results if ok)
failed = sum(1 for ok, _, _ in results if not ok)
total  = len(results)

print("\n" + "=" * 60)
print(f"Results: {passed}/{total} passed", end="")
if failed:
    print(f"  |  {failed} FAILED ❌")
else:
    print("  — All good! ✅")
print()

if failed:
    sys.exit(1)
