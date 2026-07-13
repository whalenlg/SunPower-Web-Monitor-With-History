#!/usr/bin/env python3
# import_pge_csv.py — Manually import a PG&E Green Button CSV into solar_history.db
# Usage: python3 import_pge_csv.py path/to/pge_usage.csv

import csv, sqlite3, sys, os
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), "solar_history.db")

def init_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pge_usage (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            date       TEXT NOT NULL,
            hour       INTEGER NOT NULL,
            import_kwh REAL NOT NULL DEFAULT 0,
            export_kwh REAL NOT NULL DEFAULT 0,
            cost_usd   REAL,
            UNIQUE(date, hour)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pge_date ON pge_usage(date)")
    # Migrate old schema if needed
    try:
        conn.execute("ALTER TABLE pge_usage ADD COLUMN import_kwh REAL NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE pge_usage ADD COLUMN export_kwh REAL NOT NULL DEFAULT 0")
    except:
        pass
    conn.commit()

def import_csv(conn, csv_path):
    imported = skipped = 0

    for encoding in ['utf-8-sig', 'utf-8', 'latin-1']:
        try:
            with open(csv_path, newline='', encoding=encoding) as f:
                lines = f.readlines()
            break
        except UnicodeDecodeError:
            continue
    else:
        print("Could not decode CSV")
        return 0

    print(f"CSV preview:")
    for i, l in enumerate(lines[:8]):
        print(f"  {i}: {l.rstrip()}")

    # Find header row
    data_start = 0
    for i, line in enumerate(lines):
        if 'TYPE' in line and 'DATE' in line and 'START' in line:
            data_start = i
            break

    print(f"Header line {data_start}: {lines[data_start]!r}")
    print(f"First data line: {lines[data_start+1]!r}" if data_start+1 < len(lines) else "No data lines!")

    reader = csv.DictReader(lines[data_start:])
    for row in reader:
        try:
            # Strip all keys and values of whitespace
            row = {k.strip(): (v.strip() if v else '') for k, v in row.items() if k}

            date_str   = row.get('DATE','')
            time_str   = row.get('START TIME','00:00')
            # Try import/export columns first, fall back to usage
            import_kwh = float(row.get('IMPORT (kWh)') or row.get('USAGE (kWh)') or row.get('USAGE') or 0)
            export_kwh = float(row.get('EXPORT (kWh)') or 0)
            cost_str   = (row.get('COST') or '').replace('$','')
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
            conn.execute(
                "INSERT OR REPLACE INTO pge_usage (date, hour, usage_kwh, import_kwh, export_kwh, cost_usd) VALUES (?,?,?,?,?,?)",
                (dt.strftime('%Y-%m-%d'), hour, usage_kwh, import_kwh, export_kwh, cost_usd)
            )
            imported += 1
        except Exception as e:
            print(f"  Skipped row: {e} | {dict(row)}")
            skipped += 1

    conn.commit()
    return imported

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: python3 {sys.argv[0]} path/to/pge_usage.csv")
        sys.exit(1)

    csv_path = sys.argv[1]
    if not os.path.exists(csv_path):
        print(f"File not found: {csv_path}")
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    count = import_csv(conn, csv_path)
    
    # Show summary
    row = conn.execute("SELECT COUNT(*), MIN(date), MAX(date), SUM(import_kwh), SUM(export_kwh) FROM pge_usage").fetchone()
    conn.close()

    print(f"\nImported {count} records from {csv_path}")
    print(f"Database now has {row[0]} PGE records from {row[1]} to {row[2]}")
    print(f"Total import: {row[3] or 0:.2f} kWh, Total export: {row[4] or 0:.2f} kWh")
