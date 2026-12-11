#!/usr/bin/env bash
# install_macos.sh — macOS installer for Solar Dashboard + Collector
#
# Run from the repo root:
#   chmod +x install_macos.sh
#   ./install_macos.sh
#
# Re-running this script is safe: it updates the venv and reloads services
# without touching an existing .solar_config.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$REPO_DIR/venv"
LOG_DIR="$REPO_DIR/logs"
DB_DIR="$HOME/solar_dashboard"
CONFIG_FILE="$REPO_DIR/.solar_config"
CONFIG_EXAMPLE="$REPO_DIR/.solar_config.example"
LAUNCH_AGENTS="$HOME/Library/LaunchAgents"

BOLD='\033[1m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

banner() { echo -e "${BOLD}$*${NC}"; }
ok()     { echo -e "  ${GREEN}✓${NC}  $*"; }
warn()   { echo -e "  ${YELLOW}!${NC}  $*"; }
err()    { echo -e "  ${RED}✗${NC}  $*"; }

echo ""
banner "================================================="
banner "  Solar Dashboard + Collector — macOS Installer"
banner "================================================="
echo ""

# ── 1. Find Python 3 ─────────────────────────────────────────────────────────
PYTHON=""
for candidate in python3 python; do
    if command -v "$candidate" &>/dev/null; then
        ver=$("$candidate" --version 2>&1 || true)
        if [[ "$ver" == Python\ 3* ]]; then
            PYTHON="$(command -v "$candidate")"
            break
        fi
    fi
done

if [[ -z "$PYTHON" ]]; then
    err "Python 3 not found."
    echo "     Install via Homebrew:  brew install python3"
    echo "     Or download from:      https://python.org"
    exit 1
fi

ok "Python: $("$PYTHON" --version)"

# ── 2. Create virtual environment ────────────────────────────────────────────
if [[ ! -d "$VENV_DIR" ]]; then
    echo "  Creating virtual environment ..."
    "$PYTHON" -m venv "$VENV_DIR"
fi
VENV_PYTHON="$VENV_DIR/bin/python3"
ok "Venv: $VENV_DIR"

# ── 3. Install Python dependencies ───────────────────────────────────────────
echo "  Installing dependencies (flask, requests) ..."
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet flask requests
ok "Dependencies installed"

# ── 4. Create directories ────────────────────────────────────────────────────
mkdir -p "$LOG_DIR"
mkdir -p "$DB_DIR"
ok "Directories: $LOG_DIR, $DB_DIR"

# ── 5. Create .solar_config if missing ───────────────────────────────────────
if [[ ! -f "$CONFIG_FILE" ]]; then
    if [[ -f "$CONFIG_EXAMPLE" ]]; then
        cp "$CONFIG_EXAMPLE" "$CONFIG_FILE"
        # Set a concrete default DB path so the user can see where it goes
        sed -i '' "s|^SOLAR_DB_PATH=.*|SOLAR_DB_PATH=$DB_DIR/solar_history.db|" "$CONFIG_FILE"
    fi
    echo ""
    warn ".solar_config created from example. Edit it before continuing."
    echo ""
    echo "     File: $CONFIG_FILE"
    echo ""
    echo "     Required settings:"
    echo "       PVS_IP=     your gateway's LAN IP address"
    echo "       PVS_PASS=   last 5 characters of the gateway serial number"
    echo ""
    echo "     Optional:"
    echo "       ALERT_PHONE=   E.164 format, e.g. +15555550123"
    echo ""
    read -r -p "  Press Enter when you have saved .solar_config ..."
    echo ""
else
    ok ".solar_config already exists — leaving it unchanged"
fi

# ── 6. Generate and install launchd plists ───────────────────────────────────
mkdir -p "$LAUNCH_AGENTS"

write_plist() {
    local label="$1"
    local script="$2"
    local stdout_path="$3"
    local stderr_path="$4"
    local dest="$LAUNCH_AGENTS/${label}.plist"

    cat > "$dest" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${VENV_PYTHON}</string>
        <string>${script}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${REPO_DIR}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>${stdout_path}</string>
    <key>StandardErrorPath</key>
    <string>${stderr_path}</string>
</dict>
</plist>
EOF
    ok "Wrote $dest"
}

write_plist "com.solar.proxy" \
    "$REPO_DIR/html/proxy.py" \
    "$LOG_DIR/proxy.log" \
    "$LOG_DIR/proxy.err"

write_plist "com.solar.collector" \
    "$REPO_DIR/collector/solar_collector.py" \
    "$LOG_DIR/collector.log" \
    "$LOG_DIR/collector.err"

# ── 7. Reload launchd services ───────────────────────────────────────────────
for label in com.solar.proxy com.solar.collector; do
    plist_path="$LAUNCH_AGENTS/${label}.plist"
    # Unload silently if already loaded
    launchctl unload "$plist_path" 2>/dev/null || true
    launchctl load "$plist_path"
    ok "Loaded: $label"
done

echo ""
banner "================================================="
banner "  Installation complete!"
banner "================================================="
echo ""
echo "  Dashboard:  http://localhost:5550/solar_dashboard.html"
echo "  Logs:       $LOG_DIR/"
echo ""
echo "  Services start automatically at login."
echo ""
echo "  To stop services:"
echo "    launchctl unload ~/Library/LaunchAgents/com.solar.proxy.plist"
echo "    launchctl unload ~/Library/LaunchAgents/com.solar.collector.plist"
echo ""
echo "  To uninstall, also delete:"
echo "    ~/Library/LaunchAgents/com.solar.proxy.plist"
echo "    ~/Library/LaunchAgents/com.solar.collector.plist"
echo ""
