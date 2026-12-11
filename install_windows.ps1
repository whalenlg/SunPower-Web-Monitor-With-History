# install_windows.ps1 - Windows 11 installer for Solar Dashboard + Collector
#
# Run from the repo root directory.  Does not require Administrator.
#
# From File Explorer: right-click install_windows.ps1 -> "Run with PowerShell"
# From PowerShell:    .\install_windows.ps1
#
# If you see a "running scripts is disabled" error, run this first (once):
#   Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
#
# Re-running this script is safe: it updates the venv and re-registers
# services without touching an existing .solar_config.

$ErrorActionPreference = "Stop"

$RepoDir       = $PSScriptRoot
$VenvDir       = Join-Path $RepoDir "venv"
$LogDir        = Join-Path $RepoDir "logs"
$DbDir         = Join-Path $env:USERPROFILE "solar_dashboard"
$ConfigFile    = Join-Path $RepoDir ".solar_config"
$ConfigExample = Join-Path $RepoDir ".solar_config.example"

function Write-Banner($msg) { Write-Host $msg -ForegroundColor Cyan }
function Write-Ok($msg)     { Write-Host "  [OK]  $msg" -ForegroundColor Green }
function Write-Warn($msg)   { Write-Host "  [!]   $msg" -ForegroundColor Yellow }
function Write-Err($msg)    { Write-Host "  [ERR] $msg" -ForegroundColor Red }

Write-Host ""
Write-Banner "================================================="
Write-Banner "  Solar Dashboard + Collector - Windows Installer"
Write-Banner "================================================="
Write-Host ""

# -- 1. Find Python 3 ---------------------------------------------------------
$Python = $null
foreach ($cmd in @("python", "py", "python3")) {
    try {
        $ver = & $cmd --version 2>&1
        if ("$ver" -match "Python 3") {
            $Python = (Get-Command $cmd -ErrorAction SilentlyContinue).Source
            if ($Python) {
                Write-Ok "Python: $ver ($Python)"
                break
            }
        }
    } catch {}
}

if (-not $Python) {
    Write-Err "Python 3 not found."
    Write-Host "     Download and install Python 3.9+ from https://python.org"
    Write-Host "     Check 'Add Python to PATH' during installation, then rerun this script."
    Read-Host "Press Enter to exit"
    exit 1
}

# -- 2. Create virtual environment --------------------------------------------
if (-not (Test-Path $VenvDir)) {
    Write-Host "  Creating virtual environment ..."
    & $Python -m venv $VenvDir
}
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$PipExe    = Join-Path $VenvDir "Scripts\pip.exe"
Write-Ok "Venv: $VenvDir"

# -- 3. Install Python dependencies -------------------------------------------
Write-Host "  Installing dependencies (flask, requests) ..."
# pip writes deprecation/warning notices to stderr; temporarily allow errors
# so they do not trigger $ErrorActionPreference = "Stop"
$prevEAP = $ErrorActionPreference; $ErrorActionPreference = "Continue"
& $PipExe install --quiet --upgrade pip 2>&1 | Out-Null
$pipOut  = & $PipExe install --quiet flask requests 2>&1
$pipExit = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($pipExit -ne 0) {
    Write-Err "Dependency installation failed (exit $pipExit):"
    $pipOut | ForEach-Object { Write-Err "  $_" }
    exit 1
}
Write-Ok "Dependencies installed"

# -- 4. Create directories ----------------------------------------------------
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
New-Item -ItemType Directory -Force -Path $DbDir  | Out-Null
Write-Ok "Directories: $LogDir, $DbDir"

# -- 5. Create .solar_config if missing ---------------------------------------
if (-not (Test-Path $ConfigFile)) {
    if (Test-Path $ConfigExample) {
        $lines = Get-Content $ConfigExample
        $out   = foreach ($line in $lines) {
            if     ($line -match '^SOLAR_DB_PATH=')    { "SOLAR_DB_PATH=$DbDir\solar_history.db" }
            elseif ($line -match '^ALERT_SMS_ENABLE=') { "ALERT_SMS_ENABLE=False" }
            else   { $line }
        }
        $out | Set-Content $ConfigFile -Encoding UTF8
    }

    Write-Host ""
    Write-Warn ".solar_config created from example. Edit it before continuing."
    Write-Host ""
    Write-Host "     File: $ConfigFile"
    Write-Host ""
    Write-Host "     Required settings:"
    Write-Host "       PVS_IP=    your gateway's LAN IP address"
    Write-Host "       PVS_PASS=  last 5 characters of the gateway serial number"
    Write-Host ""
    Write-Host "     Note: SMS alerts are not supported on Windows (auto-disabled)."
    Write-Host ""
    Read-Host "  Press Enter when you have saved .solar_config"
    Write-Host ""
} else {
    Write-Ok ".solar_config already exists - leaving it unchanged"
}

# -- 6. Generate wrapper scripts that capture output to log files --------------
# Task Scheduler does not natively redirect stdout/stderr, so each service
# runs via a small PowerShell wrapper that appends output to a log file.

$ProxyWrapper     = Join-Path $LogDir "run_proxy.ps1"
$CollectorWrapper = Join-Path $LogDir "run_collector.ps1"
$ProxyScript      = Join-Path $RepoDir "html\proxy.py"
$CollectorScript  = Join-Path $RepoDir "collector\solar_collector.py"
$ProxyLog         = Join-Path $LogDir "proxy.log"
$CollectorLog     = Join-Path $LogDir "collector.log"

Set-Content -Path $ProxyWrapper -Encoding UTF8 -Value @"
# Auto-generated by install_windows.ps1 - do not edit manually
Set-Location '$RepoDir'
& '$PythonExe' '$ProxyScript' *>> '$ProxyLog'
"@

Set-Content -Path $CollectorWrapper -Encoding UTF8 -Value @"
# Auto-generated by install_windows.ps1 - do not edit manually
Set-Location '$RepoDir'
& '$PythonExe' '$CollectorScript' *>> '$CollectorLog'
"@

Write-Ok "Wrapper scripts written to $LogDir"

# -- 7. Register Task Scheduler tasks -----------------------------------------
$PsExe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"

function Register-SolarTask {
    param($TaskName, $WrapperScript)

    # Remove existing task silently
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

    $psArgs    = "-NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WrapperScript`""
    $Action    = New-ScheduledTaskAction -Execute $PsExe -Argument $psArgs -WorkingDirectory $RepoDir
    $Trigger   = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
    $Settings  = New-ScheduledTaskSettingsSet `
        -RestartCount 10 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -StartWhenAvailable

    Register-ScheduledTask `
        -TaskName  $TaskName `
        -Action    $Action `
        -Trigger   $Trigger `
        -Principal $Principal `
        -Settings  $Settings `
        -Force | Out-Null

    Write-Ok "Registered task: $TaskName"
}

Register-SolarTask "Solar Proxy"     $ProxyWrapper
Register-SolarTask "Solar Collector" $CollectorWrapper

# -- 8. Start tasks immediately -----------------------------------------------
Write-Host "  Starting services ..."
Start-ScheduledTask -TaskName "Solar Proxy"
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName "Solar Collector"
Write-Ok "Services started"

Write-Host ""
Write-Banner "================================================="
Write-Banner "  Installation complete!"
Write-Banner "================================================="
Write-Host ""
Write-Host "  Dashboard:  http://localhost:5550/solar_dashboard.html"
Write-Host "  Logs:       $LogDir"
Write-Host ""
Write-Host "  Services start automatically at login."
Write-Host "  You can manage them in Task Scheduler under 'Solar Proxy'"
Write-Host "  and 'Solar Collector'."
Write-Host ""
Write-Host "  To stop services:"
Write-Host "    Stop-ScheduledTask -TaskName 'Solar Proxy'"
Write-Host "    Stop-ScheduledTask -TaskName 'Solar Collector'"
Write-Host ""
Write-Host "  To uninstall:"
Write-Host "    Stop-ScheduledTask  -TaskName 'Solar Proxy'"
Write-Host "    Stop-ScheduledTask  -TaskName 'Solar Collector'"
Write-Host "    Unregister-ScheduledTask -TaskName 'Solar Proxy'     -Confirm:`$false"
Write-Host "    Unregister-ScheduledTask -TaskName 'Solar Collector' -Confirm:`$false"
Write-Host ""
