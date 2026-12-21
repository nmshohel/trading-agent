<#
.SYNOPSIS
  Register a Task Scheduler task that starts MT5 + the trading worker at log-on.

.DESCRIPTION
  Runs start-trading-agent.ps1 hidden when the current Windows user logs on, in that
  user's desktop session (required by the MetaTrader5 Python API). For a fully
  hands-off start after power-on, enable Windows automatic sign-in for this user.

  Remove with: Unregister-ScheduledTask -TaskName TradingAgentAutoStart -Confirm:$false
#>

param(
  [string]$ProjectRoot = "D:\AI-Project\trading-agent",
  [string]$TaskName = "TradingAgentAutoStart",
  [int]$DelaySeconds = 45
)

$ErrorActionPreference = "Stop"
$Launcher = Join-Path $ProjectRoot "infra\windows\start-trading-agent.ps1"
if (-not (Test-Path $Launcher)) { throw "Launcher not found: $Launcher" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Launcher`" -ProjectRoot `"$ProjectRoot`"" `
  -WorkingDirectory $ProjectRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# Give the network and the desktop a moment after log-on
$trigger.Delay = "PT{0}S" -f $DelaySeconds
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -MultipleInstances IgnoreNew `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
  -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
  -Principal $principal -Settings $settings `
  -Description "Start Exness MT5 + trading worker at log-on (keeps the worker running)" `
  -Force | Out-Null

Write-Host "Task '$TaskName' registered for $user (runs $DelaySeconds s after log-on)."
