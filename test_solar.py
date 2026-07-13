#!/usr/bin/env python3
# test_solar.py — Regression tests for the Solar Dashboard
# Run after any restart or deployment to verify everything is connected.
# Usage: python3 test_solar.py

import requests
import sqlite3
import subprocess
import sys
import os
import json
import time
from datetime import datetime

BASE_URL = "http://localhost:5550"
PASS_MARK = "✅"
FAIL_MARK = "❌"
WARN_MARK = "⚠️ "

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
    running = "proxy.py" in r.stdout
    return running, "proxy.py is running" if running else "proxy.py NOT found in process list"

def check_proxy_root():
    r = requests.get(f"{BASE_URL}/", timeout=5)
    ok = r.status_code == 200 and "Solar proxy" in r.text
    return ok, f"HTTP {r.status_code} — {r.text[:50].strip()}"

def check_proxy_dashboard():
    r = requests.get(f"{BASE_URL}/solar_dashboard.html", timeout=5)
    ok = r.status_code == 200 and "PVS Solar" in r.text
    return ok, f"HTTP {r.status_code} — dashboard {'found' if ok else 'NOT found'}"

test("Proxy process running", check_proxy_process)
test("Proxy root endpoint", check_proxy_root)
test("Dashboard HTML served", check_proxy_dashboard)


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

test("Settings endpoint", check_settings_endpoint)
test("Database path configured", check_db_path)
test("PVS IP configured", check_pvs_ip)
test("Alert phone configured", check_phone)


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
    ok = count > 0 and age < 1800  # latest snapshot within 30 minutes
    return ok, f"{count:,} snapshots, latest {age}s ago"

def check_pge_table():
    if not db_path or not os.path.exists(db_path):
        return False, "Database not found"
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM pge_usage").fetchone()[0]
        latest = conn.execute("SELECT MAX(date) FROM pge_usage").fetchone()[0]
        conn.close()
        ok = count > 0
        return ok, f"{count:,} PGE records, latest: {latest or 'none'}"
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

test("Database file exists", check_db_exists)
test("Snapshots table (recent data)", check_snapshots_table)
test("PGE usage table", check_pge_table)
test("Alerts table", check_alerts_table)


# ── 4. Collector process ──────────────────────────────────────
print("\n📊 Collector Service")

def check_collector_process():
    r = subprocess.run(["ps", "aux"], capture_output=True, text=True)
    running = "solar_collector.py" in r.stdout
    return running, "solar_collector.py is running" if running else "solar_collector.py NOT running"

def check_collector_log():
    # Find log in possible locations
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
            # Check for recent save
            recent_saves = [l for l in lines[-20:] if "Saved:" in l]
            ok = len(recent_saves) > 0
            return ok, f"Last line: {last[:80]}"
    return False, "collector.log not found"

test("Collector process running", check_collector_process)
test("Collector log has recent saves", check_collector_log)


# ── 5. API endpoints ──────────────────────────────────────────
print("\n🌐 API Endpoints")

def check_history_api():
    r = requests.get(f"{BASE_URL}/history?period=days", timeout=10)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        rows = len(d.get("aggregated", []))
        return ok, f"{rows} aggregated rows"
    return False, f"HTTP {r.status_code}"

def check_panels_api():
    r = requests.get(f"{BASE_URL}/history/panels?period=days", timeout=10)
    ok = r.status_code == 200
    if ok:
        d = r.json()
        panels = len(d.get("panels", {}))
        return ok, f"{panels} panels"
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

test("History API (/history)", check_history_api)
test("Panel history API (/history/panels)", check_panels_api)
test("Weather API (/weather)", check_weather_api)
test("Accumulated API (/accumulated)", check_accumulated_api)
test("Alerts API (/alerts)", check_alerts_api)


# ── 6. PVS connectivity ───────────────────────────────────────
print("\n🔌 PVS Connection")

pvs_ip = settings.get("pvs_ip", "192.168.1.44")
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
        devices = d.get("devices", [])
        inverters = [x for x in devices if x.get("TYPE") == "SOLARBRIDGE"]
        meters    = [x for x in devices if "METER" in x.get("TYPE","")]
        return ok, f"{len(inverters)} inverters, {len(meters)} meters"
    return False, f"HTTP {r.status_code} — check PVS IP and password"

test("PVS device list", check_pvs_devices)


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
