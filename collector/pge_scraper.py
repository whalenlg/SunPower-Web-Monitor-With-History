#!/usr/bin/env python3
# pge_scraper.py — Downloads PG&E usage data via opower GraphQL API
# Uses Playwright only to log in and extract session cookies,
# then calls the API directly with requests. No UI clicking needed.

import asyncio, csv, json, logging, os, sqlite3, subprocess, sys, time, requests
from datetime import datetime, timedelta

# ── Configuration ─────────────────────────────────────────────────────────────
DB_PATH      = os.path.join(os.path.dirname(__file__), "solar_history.db")
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "pge_downloads")
DAYS_BACK    = 30

# Your account URNs (extracted from HAR file)
ACCOUNT_URN  = "urn:opower:v1:account:pge:uuid:86d73801-172a-11ef-9e9a-000017009d23"
CUSTOMER_URN = "urn:opower:customer:uuid:252b8683-d22b-11e3-9228-22ec3b633f13"
GRAPHQL_URL  = "https://pge.opower.com/ei/edge/apis/dsm-graphql-v1/cws/graphql"
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger(__name__)


def keychain_get(account):
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-a", account, "-s", "solar_pge", "-w"],
            capture_output=True, text=True, check=True
        )
        return r.stdout.strip()
    except subprocess.CalledProcessError:
        log.error(f"Keychain entry '{account}' not found.")
        log.error(f"Run: security add-generic-password -a \"{account}\" -s \"solar_pge\" -w \"VALUE\"")
        sys.exit(1)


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
    try:
        conn.execute("ALTER TABLE pge_usage ADD COLUMN import_kwh REAL NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE pge_usage ADD COLUMN export_kwh REAL NOT NULL DEFAULT 0")
        conn.commit()
    except:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pge_date ON pge_usage(date)")
    conn.commit()


def import_csv(conn, csv_path):
    imported = skipped = 0
    # Try multiple encodings PG&E may use
    for encoding in ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252']:
        try:
            with open(csv_path, newline='', encoding=encoding) as f:
                lines = f.readlines()
            log.info(f"Read CSV with encoding: {encoding}")
            break
        except UnicodeDecodeError:
            continue
    else:
        log.error("Could not decode CSV with any known encoding")
        return 0

    log.info("CSV preview:")
    for i, l in enumerate(lines[:8]):
        log.info(f"  {i}: {l.rstrip()}")

    # Find header row
    data_start = 0
    for i, line in enumerate(lines):
        if any(x in line.upper() for x in ['TYPE', 'DATE', 'USAGE', 'START']):
            data_start = i
            break

    reader = csv.DictReader(lines[data_start:])
    for row in reader:
        try:
            # Flexible column matching
            date_str  = next((v.strip().strip('"') for k,v in row.items()
                             if 'start date' in k.lower() or ('date' in k.lower() and 'end' not in k.lower())), '')
            time_str  = next((v.strip().strip('"') for k,v in row.items()
                             if 'start time' in k.lower() or ('time' in k.lower() and 'end' not in k.lower())), '00:00')
            usage_str = next((v.strip().strip('"') for k,v in row.items()
                             if 'usage' in k.lower() or 'consumption' in k.lower()), '0')
            cost_str  = next((v.strip().strip('"').replace('$','') for k,v in row.items()
                             if k.lower() == 'cost'), '')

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

            hour = 0
            for fmt in ['%H:%M', '%I:%M %p', '%H:%M:%S']:
                try:
                    hour = datetime.strptime(time_str.strip(), fmt).hour
                    break
                except ValueError:
                    continue

            usage_kwh = float(usage_str) if usage_str else 0.0
            cost_usd  = float(cost_str) if cost_str else None

            import_kwh = float(next((v.strip().strip('"') for k,v in row.items() if 'import' in k.lower()), usage_str) or 0)
            export_kwh = float(next((v.strip().strip('"') for k,v in row.items() if 'export' in k.lower()), '0') or 0)
            conn.execute(
                "INSERT OR REPLACE INTO pge_usage (date, hour, import_kwh, export_kwh, cost_usd) VALUES (?, ?, ?, ?, ?)",
                (dt.strftime('%Y-%m-%d'), hour, import_kwh, export_kwh, cost_usd)
            )
            imported += 1
        except Exception:
            skipped += 1

    conn.commit()
    log.info(f"Imported {imported} records, skipped {skipped}")
    return imported


# ── Step 1: Use Playwright just to log in and get cookies ────────────────────

async def get_session_cookies(username, password):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        log.error("Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            args=['--disable-blink-features=AutomationControlled']
        )
        context = await browser.new_context(
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
            viewport={'width': 1280, 'height': 900},
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = await context.new_page()

        try:
            log.info("Loading PG&E login page...")
            await page.goto(
                "https://myaccount.pge.com/myaccount/s/login/?language=en_US",
                wait_until="domcontentloaded", timeout=60000
            )
            await page.wait_for_timeout(4000)

            log.info("Filling credentials...")
            username_field = await page.wait_for_selector(
                'input[name="username"], input[type="email"]',
                state='visible', timeout=15000
            )
            await username_field.click()
            await username_field.type(username, delay=80)

            password_field = await page.wait_for_selector(
                'input[type="password"]', state='visible', timeout=10000
            )
            await password_field.click()
            await password_field.type(password, delay=80)
            await page.wait_for_timeout(500)

            submit = await page.wait_for_selector(
                'button[type="submit"], button:has-text("Sign In")',
                state='visible', timeout=10000
            )
            await submit.click()
            log.info("Clicked Sign In...")
            await page.wait_for_load_state("networkidle", timeout=60000)
            await page.wait_for_timeout(3000)

            # Handle 2FA if needed
            if 'login' in page.url.lower() or 'verify' in page.url.lower() or 'challenge' in page.url.lower():
                log.info("=" * 60)
                log.info("2FA REQUIRED — complete it in the browser window.")
                log.info("Script continues automatically once logged in.")
                log.info("=" * 60)
                for i in range(36):
                    await page.wait_for_timeout(5000)
                    if 'login' not in page.url.lower() and 'verify' not in page.url.lower() and 'challenge' not in page.url.lower():
                        log.info("2FA complete!")
                        break
                    log.info(f"Waiting for 2FA... {(i+1)*5}s")
                else:
                    log.error("Timed out waiting for 2FA")
                    await browser.close()
                    return None

            # Navigate to the usage page so opower cookies get set
            log.info("Loading usage page to initialize opower session...")
            await page.goto(
                "https://myaccount.pge.com/myaccount/s/usageandconsumption-homepage",
                wait_until="networkidle", timeout=30000
            )
            await page.wait_for_timeout(5000)
            log.info(f"Usage page loaded: {page.url}")

            # Intercept the opower GraphQL API call directly from the browser
            log.info("Triggering Green Button download to intercept API call...")

            captured = {"headers": None, "job_uuid": None, "csv_url": None}

            async def handle_response(response):
                if "dsm-graphql" in response.url and response.status == 200:
                    try:
                        body = await response.json()
                        if body.get("data", {}).get("generateUsageExportFile"):
                            captured["job_uuid"] = body["data"]["generateUsageExportFile"]["uuid"]
                            log.info(f"Captured job UUID: {captured['job_uuid']}")
                        if body.get("data", {}).get("exportJob", {}).get("result"):
                            captured["csv_url"] = body["data"]["exportJob"]["result"]
                            log.info(f"Captured CSV URL: {captured['csv_url'][:60]}...")
                    except:
                        pass

            async def handle_request(request):
                if "dsm-graphql" in request.url and not captured["headers"]:
                    try:
                        body = json.loads(request.post_data or "{}")
                        if body.get("operationName") == "WUE_GenerateUsageExportFile":
                            captured["headers"] = dict(request.headers)
                            log.info("Captured opower request headers")
                    except:
                        pass

            page.on("request", handle_request)
            page.on("response", handle_response)

            # Click the Green Button on the page to trigger the API call
            log.info("Looking for Green Button to trigger download...")
            await page.wait_for_timeout(8000)  # wait for page widgets to fully load

            for sel in [
                'button:has-text("Green Button")', 'a:has-text("Green Button")',
                'button:has-text("Download My Data")', 'a:has-text("Download My Data")',
                '[title*="Green Button"]', '[aria-label*="Green Button"]',
                'img[alt*="green-button"]', '.green-button',
            ]:
                try:
                    el = await page.wait_for_selector(sel, state="visible", timeout=4000)
                    await el.click()
                    log.info(f"Clicked: {sel}")
                    break
                except:
                    continue

            # Wait for the API calls to complete
            log.info("Waiting for export job to complete in browser...")
            for i in range(60):
                await page.wait_for_timeout(3000)
                if captured["csv_url"]:
                    log.info("CSV URL captured!")
                    break
                if captured["headers"] and i % 5 == 0:
                    log.info(f"Job running... ({i*3}s)")
            
            await browser.close()

            if captured["csv_url"]:
                return {"type": "url", "url": captured["csv_url"]}
            elif captured["headers"]:
                return {"type": "headers", "headers": captured["headers"]}
            else:
                log.error("Could not capture API call — make sure you clicked Green Button in the browser")
                return None

        except Exception as e:
            log.error(f"Login error: {e}", exc_info=True)
            await page.screenshot(path=os.path.join(DOWNLOAD_DIR, "error.png"))
            await browser.close()
            return None


# ── Step 2: Call opower GraphQL API directly with cookies ────────────────────

def download_usage_with_headers(headers_in):
    headers = dict(headers_in)
    headers.update({
        "content-type": "application/json",
        "accept": "*/*",
        "origin": "https://myaccount.pge.com",
        "referer": "https://myaccount.pge.com/",
        "opower-selected-entities": json.dumps([CUSTOMER_URN]),
        "x-requested-with": "XMLHttpRequest",
    })

    # ── Generate export job ───────────────────────────────────────────────────
    log.info("Requesting usage export from opower API...")
    generate_mutation = """
mutation WUE_GenerateUsageExportFile($usageExportFileConfigurationInput: UsageExportFileConfigurationInput) {
  generateUsageExportFile(
    usageExportFileConfigurationInput: $usageExportFileConfigurationInput
  ) {
    uuid
    __typename
  }
}"""

    generate_vars = {
        "usageExportFileConfigurationInput": {
            "urns": [ACCOUNT_URN],
            "utilityCode": "pge",
            "forceLegacyData": False,
            "maxAgeOfDataInDays": 1095,
            "messages": [
                {"key": "HEADER_TYPE",       "value": "TYPE"},
                {"key": "HEADER_DATE",       "value": "DATE"},
                {"key": "HEADER_USAGE",      "value": "USAGE"},
                {"key": "HEADER_UNITS",      "value": "UNITS"},
                {"key": "HEADER_NOTES",      "value": "NOTES"},
                {"key": "HEADER_START_TIME", "value": "START TIME"},
                {"key": "HEADER_END_TIME",   "value": "END TIME"},
                {"key": "HEADER_START_DATE", "value": "START DATE"},
                {"key": "HEADER_END_DATE",   "value": "END DATE"},
                {"key": "HEADER_COST",       "value": "COST"},
                {"key": "HEADER_IMPORT",     "value": "IMPORT"},
                {"key": "HEADER_EXPORT",     "value": "EXPORT"},
                {"key": "HEADER_NET",        "value": "NET"},
                {"key": "HEADER_CONSUMED",   "value": "USAGE"},
                {"key": "HEADER_GENERATED",  "value": "PRODUCTION"},
            ],
            "unitsOfMeasureAllowed": [],
            "displayNameStrategy": "UTILITY_ACCOUNT_NICKNAME_AS_DISPLAY_NAME_STRATEGY",
            "showServicePoint": False,
            "showDevice": False,
            "enableServiceAgreementAliasing": True,
            "enableFinerResolutions": False,
            "fileUtilityCode": "",
            "utilityServiceQuantityIdentifiersAllowed": [],
            "hideIntervalCosts": False,
            "hideBillingCosts": False,
            "showOnlyNetUsage": False,
            "showAccountNumber": True,
            "showAccountNickname": False,
            "accountNicknameSource": "VMODEL",
            "format": "CSV",
        },
        "locale": "en-US"
    }

    r = requests.post(GRAPHQL_URL, headers=headers,
                      json={"operationName": "WUE_GenerateUsageExportFile",
                            "variables": generate_vars,
                            "query": generate_mutation}, timeout=30)
    r.raise_for_status()
    result = r.json()
    log.info(f"Generate response: {result}")

    job_uuid = result['data']['generateUsageExportFile']['uuid']
    log.info(f"Export job UUID: {job_uuid}")

    # ── Poll until done ───────────────────────────────────────────────────────
    poll_query = """
query WUE_GetExportJob($jobUuid: ID!) {
  exportJob(jobUuid: $jobUuid) {
    uuid
    result
    isRunning
    isFailed
    isFinished
    __typename
  }
}"""

    download_url = None
    for attempt in range(30):
        time.sleep(5)
        r = requests.post(GRAPHQL_URL, headers=headers,
                          json={"operationName": "WUE_GetExportJob",
                                "variables": {"jobUuid": job_uuid, "forceLegacyData": True, "locale": "en-US"},
                                "query": poll_query}, timeout=30)
        r.raise_for_status()
        job = r.json()['data']['exportJob']
        log.info(f"Poll {attempt+1}: running={job['isRunning']} finished={job['isFinished']}")

        if job.get('isFinished') or job.get('result'):
            download_url = job.get('result')
            break
        if job.get('isFailed'):
            log.error("Export job failed")
            return None

    if not download_url:
        log.error("Export job timed out")
        return None

    # ── Download the CSV ──────────────────────────────────────────────────────
    log.info(f"Downloading CSV from: {download_url[:80]}...")
    r = requests.get(download_url, timeout=60)
    r.raise_for_status()

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    csv_path = os.path.join(DOWNLOAD_DIR, f"pge_usage_{datetime.now().strftime('%Y%m%d')}.csv")
    with open(csv_path, 'wb') as f:
        f.write(r.content)
    log.info(f"Saved {len(r.content)} bytes to {csv_path}")
    return csv_path


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    log.info("PG&E scraper starting...")
    username = keychain_get("pge_username")
    password = keychain_get("pge_password")
    log.info(f"Credentials loaded for {username}")

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    # Step 1: Login and get cookies
    cookies = await get_session_cookies(username, password)
    if not cookies:
        log.error("Failed to get session cookies")
        sys.exit(1)

    # Step 2: Download using captured URL or headers
    if not cookies:
        log.error("Failed to capture session data")
        sys.exit(1)

    if cookies.get("type") == "url":
        # Direct download URL captured from browser
        log.info("Downloading CSV from captured URL...")
        import requests as req
        r = req.get(cookies["url"], timeout=60)
        r.raise_for_status()
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        csv_path = os.path.join(DOWNLOAD_DIR, f"pge_usage_{datetime.now().strftime('%Y%m%d')}.csv")
        with open(csv_path, "wb") as f:
            f.write(r.content)
        log.info(f"Saved {len(r.content)} bytes")
    elif cookies.get("type") == "headers":
        # Use captured headers to call API
        csv_path = download_usage_with_headers(cookies["headers"])
    else:
        log.error("No usable data captured")
        sys.exit(1)

    if csv_path and os.path.exists(csv_path):
        count = import_csv(conn, csv_path)
        log.info(f"Done — {count} records imported into database")
    else:
        log.error("No CSV downloaded")

    conn.close()


if __name__ == "__main__":
    asyncio.run(main())
