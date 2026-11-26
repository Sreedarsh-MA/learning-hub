# Learning Hub Health Check and Auto-Fix
$ErrorActionPreference = "SilentlyContinue"
$Port = 8137
$HostUrl = "http://127.0.0.1:$Port/"
$TailscaleUrl = "https://sreedarsh-asuse.tail109f62.ts.net/"
$WorkDir = $PSScriptRoot
$PythonPath = "C:\Users\sreed\AppData\Local\Programs\Python\Python314\pythonw.exe"

if (-not (Test-Path $PythonPath)) {
    $PythonPath = "pythonw.exe"
}

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "       Learning Hub - Server Health Check and Fix       " -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ""

# 1. Check if port is already listening
Write-Host "[1/3] Checking port $Port status..." -ForegroundColor Gray
$conn = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1

if ($conn) {
    $pidToKill = $conn.OwningProcess
    Write-Host "      Port $Port is occupied by PID $pidToKill. Probing HTTP response..." -ForegroundColor Yellow
    try {
        $res = Invoke-WebRequest -Uri $HostUrl -TimeoutSec 3 -UseBasicParsing
        if ($res.StatusCode -eq 200) {
            Write-Host "[OK]  Server is already running and healthy (HTTP 200)!" -ForegroundColor Green
            Write-Host ""
            Write-Host "Local URL:     $HostUrl" -ForegroundColor Cyan
            Write-Host "Tailscale URL: $TailscaleUrl" -ForegroundColor Cyan
            Start-Sleep -Seconds 2
            exit 0
        }
    } catch {
        Write-Host "      Server process unresponsive. Killing PID $pidToKill..." -ForegroundColor Yellow
        Stop-Process -Id $pidToKill -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
    }
}

# 2. Start server in background
Write-Host "[2/3] Starting server in background..." -ForegroundColor Gray
$proc = Start-Process -FilePath $PythonPath -ArgumentList "serve.py" -WorkingDirectory $WorkDir -PassThru

# 3. Verify health
Write-Host "[3/3] Verifying server health..." -ForegroundColor Gray
$healthy = $false
for ($i = 0; $i -lt 8; $i++) {
    Start-Sleep -Seconds 1
    try {
        $res = Invoke-WebRequest -Uri $HostUrl -TimeoutSec 2 -UseBasicParsing
        if ($res.StatusCode -eq 200) {
            $healthy = $true
            break
        }
    } catch {}
}

if ($healthy) {
    Write-Host "[OK]  Server successfully started and healthy (HTTP 200)!" -ForegroundColor Green
} else {
    Write-Host "[!]   Server started, but did not respond with 200 in 8s. Check server.log." -ForegroundColor Red
}

Write-Host ""
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "Local URL:     $HostUrl" -ForegroundColor White
Write-Host "Tailscale URL: $TailscaleUrl" -ForegroundColor White
Write-Host "========================================================" -ForegroundColor Cyan
Start-Sleep -Seconds 2
