#Requires -Version 5.1
<#
.SYNOPSIS
  Register a Scheduled Task that keeps daily_rotate.py --daemon running.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\deploy\windows\register-task.ps1
#>
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$TaskName = "PolymarketWalletWatch"

if (-not (Test-Path $Python)) {
  Write-Error "Missing $Python — run install.ps1 first"
}
if (-not (Test-Path (Join-Path $Root ".env"))) {
  Write-Error "Missing .env — fill keys before registering the task"
}

# Remove old task if present
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction `
  -Execute $Python `
  -Argument "daily_rotate.py --daemon" `
  -WorkingDirectory $Root

# At logon of current user; restart on failure
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -StartWhenAvailable `
  -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit ([TimeSpan]::Zero)

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest

Register-ScheduledTask `
  -TaskName $TaskName `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Principal $principal `
  -Description "Polymarket follow-set rotator + live copy daemon" | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Host "Registered and started task: $TaskName"
Write-Host "Logs: $Root\out\rotate.log"
Write-Host "Stop:  Stop-ScheduledTask -TaskName $TaskName"
Write-Host "Remove: Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false"
