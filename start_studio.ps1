$ErrorActionPreference = "Stop"

$BotsRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$OfficeRoot = if ($env:STRUCTURAL_OFFICE_DIR) { $env:STRUCTURAL_OFFICE_DIR } else { "D:\Automation\structural_ai_office_starter" }

$LogsDir = Join-Path $BotsRoot "logs"
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

$OfficeOutLog = Join-Path $LogsDir "office_8000.log"
$OfficeErrLog = Join-Path $LogsDir "office_8000.err.log"
$BotsOutLog   = Join-Path $LogsDir "bots_8010.log"
$BotsErrLog   = Join-Path $LogsDir "bots_8010.err.log"

$OfficeVenvPython = Join-Path $OfficeRoot ".venv\Scripts\python.exe"
$OfficePython = if (Test-Path $OfficeVenvPython) { $OfficeVenvPython } else { (Get-Command python).Source }

$BotsVenvPython = Join-Path $BotsRoot ".venv\Scripts\python.exe"
$BotsPython = if (Test-Path $BotsVenvPython) { $BotsVenvPython } else { (Get-Command python).Source }

function Test-PortListening {
    param([int]$Port)
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    return ($null -ne $conn)
}

function Wait-EndpointReady {
    param(
        [string]$Url,
        [int]$TimeoutSeconds = 20
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -eq 200) {
                return $true
            }
        } catch {
            # Still starting up
        }
        Start-Sleep -Milliseconds 350
    }
    return $false
}

$StartedProcs = @()

try {
    Write-Host "=====================================================" -ForegroundColor Cyan
    Write-Host "  Bots Room - Design & Build Studio Launcher" -ForegroundColor Cyan
    Write-Host "=====================================================" -ForegroundColor Cyan

    # 1. Start structural_ai_office_starter on :8000 if not already listening
    if (Test-PortListening -Port 8000) {
        Write-Host "[OK] Port 8000 already listening (structural_ai_office_starter)." -ForegroundColor Yellow
    } elseif (Test-Path $OfficeRoot) {
        Write-Host "[..] Starting structural_ai_office_starter on http://127.0.0.1:8000 ..." -ForegroundColor Gray
        $officeProc = Start-Process `
            -FilePath $OfficePython `
            -ArgumentList "-m", "uvicorn", "app.main:app", "--app-dir", "backend", "--host", "127.0.0.1", "--port", "8000" `
            -WorkingDirectory $OfficeRoot `
            -RedirectStandardOutput $OfficeOutLog `
            -RedirectStandardError $OfficeErrLog `
            -WindowStyle Hidden `
            -PassThru
        $StartedProcs += $officeProc
    } else {
        Write-Host "[WARN] $OfficeRoot not found; Bots Room will run in BRIDGE: FALLBACK mode." -ForegroundColor Yellow
    }

    # 2. Start my-bots-room on :8010 if not already listening
    if (Test-PortListening -Port 8010) {
        Write-Host "[OK] Port 8010 already listening (my-bots-room)." -ForegroundColor Yellow
    } else {
        Write-Host "[..] Starting my-bots-room on http://127.0.0.1:8010 ..." -ForegroundColor Gray
        $botsProc = Start-Process `
            -FilePath $BotsPython `
            -ArgumentList "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "8010" `
            -WorkingDirectory $BotsRoot `
            -RedirectStandardOutput $BotsOutLog `
            -RedirectStandardError $BotsErrLog `
            -WindowStyle Hidden `
            -PassThru
        $StartedProcs += $botsProc
    }

    # 3. Poll health checks up to 20 seconds
    if (Test-Path $OfficeRoot) {
        $officeReady = Wait-EndpointReady -Url "http://127.0.0.1:8000/openapi.json" -TimeoutSeconds 20
        if ($officeReady) {
            Write-Host "[OK] Structural AI Office ready on :8000" -ForegroundColor Green
        } else {
            Write-Host "[WARN] Structural AI Office did not respond on :8000 within 20s (check logs\office_8000.err.log)." -ForegroundColor Yellow
        }
    }

    $botsReady = Wait-EndpointReady -Url "http://127.0.0.1:8010/api/state" -TimeoutSeconds 20
    if (-not $botsReady) {
        throw "Bots Room server failed to respond on http://127.0.0.1:8010/api/state within 20s. Check logs\bots_8010.err.log."
    }
    Write-Host "[OK] Bots Room ready on :8010" -ForegroundColor Green

    # 4. Open dashboard in default browser
    Write-Host "[..] Opening http://127.0.0.1:8010 in default browser..." -ForegroundColor Cyan
    Start-Process "http://127.0.0.1:8010"

    Write-Host ""
    Write-Host "Studio is LIVE! Keep this window open while working." -ForegroundColor Green
    Write-Host "Logs: $LogsDir" -ForegroundColor DarkGray
    Write-Host "Press Ctrl+C or close this window to stop both servers cleanly." -ForegroundColor Yellow
    Write-Host ""

    while ($true) {
        Start-Sleep -Seconds 1
    }
}
finally {
    Write-Host ""
    Write-Host "[..] Shutting down studio servers..." -ForegroundColor Yellow
    foreach ($proc in $StartedProcs) {
        if ($null -ne $proc -and -not $proc.HasExited) {
            try {
                & taskkill /F /T /PID $proc.Id 2>$null | Out-Null
            } catch {
                try {
                    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
                } catch {}
            }
        }
    }
    Write-Host "[OK] Cleanup complete." -ForegroundColor Green
}
