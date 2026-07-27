#Requires -Version 5.1
<#
.SYNOPSIS
  Install polymarket-wallet-watch on Windows VPS.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1
#>
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $Root

Write-Host "Install root: $Root"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
  Write-Error "Python not found. Install Python 3.11+ and enable PATH."
}

Write-Host "Python:" (& python --version)

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  Write-Host "Creating venv..."
  python -m venv .venv
}

& .\.venv\Scripts\python.exe -m pip install -U pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt

New-Item -ItemType Directory -Force -Path "state","out" | Out-Null

if (-not (Test-Path "config.json")) {
  Copy-Item "config.example.json" "config.json"
  Write-Host "Created config.json from example"
}

if (-not (Test-Path ".env")) {
  Copy-Item ".env.example" ".env"
  Write-Host "Created .env — EDIT IT before live trading"
} else {
  Write-Host ".env already exists — left untouched"
}

Write-Host ""
Write-Host "Next:"
Write-Host "  1) Edit $Root\.env  (POLY_PRIVATE_KEY / POLY_FUNDER_ADDRESS / POLY_LIVE_CONFIRM=YES)"
Write-Host "  2) .\.venv\Scripts\python.exe daily_rotate.py --once"
Write-Host "  3) .\.venv\Scripts\python.exe daily_rotate.py --test-auth"
Write-Host "  4) .\deploy\windows\run-daemon.cmd   OR   register-task.ps1"
Write-Host "Docs: README_WINDOWS.md"
